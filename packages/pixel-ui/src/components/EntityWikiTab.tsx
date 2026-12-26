import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  EntityWikiViewMode,
  FrameVariant,
  PixelIconName,
  WikiCategory,
  type EntityGraphEdgeItem,
  type EntityGraphNodeItem,
  type EntityGraphPayload,
  type EntityWikiFactItem,
  type EntityWikiPageItem,
  type EntityWikiSummaryItem,
} from "../types";
import { KnowledgeGraphCanvas } from "./KnowledgeGraphCanvas";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface EntityWikiTabProps {
  bridge: SeraphHostBridge;
  mobileLocked?: boolean | null;
}

const DEFAULT_GRAPH_LIMIT = 5000;

const WIKI_CATEGORIES: ReadonlyArray<WikiCategory> = [
  WikiCategory.People,
  WikiCategory.Projects,
  WikiCategory.Repos,
  WikiCategory.Decisions,
];

function categoryTone(category: string): BadgeTone {
  switch (category) {
    case WikiCategory.People:
      return BadgeTone.Ready;
    case WikiCategory.Projects:
      return BadgeTone.Working;
    case WikiCategory.Repos:
      return BadgeTone.NeedsYou;
    case WikiCategory.Decisions:
      return BadgeTone.Ready;
    default:
      return BadgeTone.Off;
  }
}

function isAbortError(err: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) return true;
  if (err instanceof DOMException && err.name === "AbortError") return true;
  if (err instanceof Error && err.name === "AbortError") return true;
  return false;
}

export function EntityWikiTab({ bridge, mobileLocked = false }: EntityWikiTabProps) {
  const [viewMode, setViewMode] = useState<EntityWikiViewMode>(EntityWikiViewMode.Graph);
  const [selectedCategory, setSelectedCategory] = useState<WikiCategory | "ALL">("ALL");
  const [searchQuery, setSearchQuery] = useState("");
  const [entities, setEntities] = useState<EntityWikiSummaryItem[]>([]);
  const [categoryCounts, setCategoryCounts] = useState<Record<string, number>>({});
  const [graphNodes, setGraphNodes] = useState<EntityGraphNodeItem[]>([]);
  const [graphEdges, setGraphEdges] = useState<EntityGraphEdgeItem[]>([]);
  const [graphCategoryCounts, setGraphCategoryCounts] = useState<Record<string, number>>({});
  const [totalNodeCount, setTotalNodeCount] = useState(0);
  const [totalEdgeCount, setTotalEdgeCount] = useState(0);
  const [graphTruncated, setGraphTruncated] = useState(false);
  const [selectedEntityId, setSelectedEntityId] = useState<string | null>(null);
  const [page, setPage] = useState<EntityWikiPageItem | null>(null);
  const [showMarkdown, setShowMarkdown] = useState(false);

  const [editingFactId, setEditingFactId] = useState<string | null>(null);
  const [editValueText, setEditValueText] = useState("");
  const [confirmForgetFactId, setConfirmForgetFactId] = useState<string | null>(null);
  const [busyFactId, setBusyFactId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [graphError, setGraphError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const pageSeqRef = useRef(0);
  const sidebarAbortRef = useRef<AbortController | null>(null);
  const pageAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      pageSeqRef.current += 1;
      sidebarAbortRef.current?.abort();
      pageAbortRef.current?.abort();
    };
  }, []);

  const loadEntityPage = useCallback(
    async (entityId: string) => {
      if (mobileLocked !== false) return;
      pageAbortRef.current?.abort();
      const controller = new AbortController();
      pageAbortRef.current = controller;
      const seq = ++pageSeqRef.current;
      setError(null);
      setEditingFactId(null);
      setConfirmForgetFactId(null);
      try {
        const resp = await bridge.apiFetch(
          `/api/memory/wiki/entities/${encodeURIComponent(entityId)}?include_history=true`,
          { cache: "no-store", signal: controller.signal },
        );
        if (!mountedRef.current || pageSeqRef.current !== seq || controller.signal.aborted) return;
        if (!resp.ok) {
          setError(`Could not load entity wiki page (HTTP ${resp.status}).`);
          return;
        }
        const data = (await resp.json()) as EntityWikiPageItem;
        if (!mountedRef.current || pageSeqRef.current !== seq || controller.signal.aborted) return;
        setSelectedEntityId(entityId);
        setPage(data);
      } catch (err) {
        if (isAbortError(err, controller.signal)) return;
        if (mountedRef.current && pageSeqRef.current === seq) {
          setError("Could not load entity wiki page.");
        }
      }
    },
    [bridge, mobileLocked],
  );

  const refreshSidebar = useCallback(
    async (
      category: WikiCategory | "ALL",
      q: string,
    ): Promise<{ entities: EntityWikiSummaryItem[]; nodes: EntityGraphNodeItem[] } | null> => {
      if (mobileLocked !== false) return null;
      sidebarAbortRef.current?.abort();
      const controller = new AbortController();
      sidebarAbortRef.current = controller;
      const seq = ++loadSeqRef.current;

      const params = new URLSearchParams();
      if (category !== "ALL") {
        params.set("category", category);
      }
      if (q.trim()) {
        params.set("q", q.trim());
      }
      const queryString = params.toString() ? `?${params.toString()}` : "";

      const graphParams = new URLSearchParams();
      if (category !== "ALL") {
        graphParams.set("category", category);
      }
      if (q.trim()) {
        graphParams.set("q", q.trim());
      }
      graphParams.set("limit", String(DEFAULT_GRAPH_LIMIT));
      const graphQuery = `?${graphParams.toString()}`;

      const [entitiesRes, graphRes] = await Promise.allSettled([
        bridge.apiFetch(`/api/memory/wiki/entities${queryString}`, {
          cache: "no-store",
          signal: controller.signal,
        }),
        bridge.apiFetch(`/api/memory/wiki/graph${graphQuery}`, {
          cache: "no-store",
          signal: controller.signal,
        }),
      ]);
      if (!mountedRef.current || loadSeqRef.current !== seq || controller.signal.aborted) return null;

      let nextEntities: EntityWikiSummaryItem[] = [];
      let nextNodes: EntityGraphNodeItem[] = [];
      if (entitiesRes.status === "fulfilled" && entitiesRes.value.ok) {
        const data = (await entitiesRes.value.json()) as {
          entities?: EntityWikiSummaryItem[];
          category_counts?: Record<string, number>;
        };
        if (!mountedRef.current || loadSeqRef.current !== seq || controller.signal.aborted) return null;
        nextEntities = Array.isArray(data.entities) ? data.entities : [];
        setEntities(nextEntities);
        if (data.category_counts && typeof data.category_counts === "object") {
          setCategoryCounts(data.category_counts);
        }
      } else if (entitiesRes.status === "rejected" && isAbortError(entitiesRes.reason, controller.signal)) {
        return null;
      } else {
        const status = entitiesRes.status === "fulfilled" ? entitiesRes.value.status : 0;
        setError(
          status === 401 || status === 403
            ? "Operator sign-in required to browse Entity Wiki."
            : "Could not load Entity Wiki directory.",
        );
        setEntities([]);
      }

      if (graphRes.status === "fulfilled" && graphRes.value.ok) {
        const gData = (await graphRes.value.json()) as EntityGraphPayload;
        if (!mountedRef.current || loadSeqRef.current !== seq || controller.signal.aborted) return null;
        nextNodes = Array.isArray(gData.nodes) ? gData.nodes : [];
        const nextEdges = Array.isArray(gData.edges) ? gData.edges : [];
        setGraphNodes(nextNodes);
        setGraphEdges(nextEdges);
        setGraphCategoryCounts(
          gData.category_counts && typeof gData.category_counts === "object"
            ? gData.category_counts
            : {},
        );
        setTotalNodeCount(
          typeof gData.total_node_count === "number" ? gData.total_node_count : nextNodes.length,
        );
        setTotalEdgeCount(
          typeof gData.total_edge_count === "number" ? gData.total_edge_count : nextEdges.length,
        );
        setGraphTruncated(Boolean(gData.truncated));
        setGraphError(null);
      } else if (graphRes.status === "rejected" && isAbortError(graphRes.reason, controller.signal)) {
        return null;
      } else {
        const gStatus = graphRes.status === "fulfilled" ? graphRes.value.status : 0;
        setGraphNodes([]);
        setGraphEdges([]);
        setTotalNodeCount(0);
        setTotalEdgeCount(0);
        setGraphTruncated(false);
        setGraphError(
          gStatus === 401 || gStatus === 403
            ? "Operator sign-in required to inspect the knowledge graph."
            : "Could not load knowledge graph.",
        );
      }
      return { entities: nextEntities, nodes: nextNodes };
    },
    [bridge, mobileLocked],
  );

  const loadDirectory = useCallback(
    async (category: WikiCategory | "ALL", q: string, preferredEntityId?: string | null) => {
      if (mobileLocked !== false) return;
      const loadPageSeq = pageSeqRef.current;
      setLoading(true);
      setError(null);
      const result = await refreshSidebar(category, q);
      if (!mountedRef.current || result === null) return;
      setLoading(false);

      // Do not overwrite an entity page selected/focused while the directory fetch was in flight.
      if (pageSeqRef.current !== loadPageSeq) return;

      const candidateId =
        preferredEntityId
        && (result.entities.some((item) => item.entity_id === preferredEntityId)
          || result.nodes.some((item) => item.entity_id === preferredEntityId))
          ? preferredEntityId
          : result.entities[0]?.entity_id ?? result.nodes[0]?.entity_id ?? null;
      if (candidateId) {
        await loadEntityPage(candidateId);
      } else {
        pageAbortRef.current?.abort();
        pageSeqRef.current += 1;
        setSelectedEntityId(null);
        setPage(null);
      }
    },
    [loadEntityPage, mobileLocked, refreshSidebar],
  );

  useEffect(() => {
    void loadDirectory(selectedCategory, searchQuery, selectedEntityId);
    // Intentionally triggered when category or mobileLocked changes; search submits explicitly.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedCategory, mobileLocked]);

  const handleSaveEdit = async (fact: EntityWikiFactItem, event: FormEvent) => {
    event.preventDefault();
    const trimmed = editValueText.trim();
    if (!trimmed || !page) return;
    const targetEntityId = page.entity_id;
    const reqSeq = ++pageSeqRef.current;
    setBusyFactId(fact.fact_id);
    setStatusMessage(null);
    setError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/memory/wiki/entities/${encodeURIComponent(targetEntityId)}/facts/${encodeURIComponent(fact.fact_id)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            value_text: trimmed,
            expected_revision: fact.revision,
          }),
        },
      );
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(
          resp.status === 409
            ? "Fact changed elsewhere. Reload and reapply your edit."
            : `Could not update fact (HTTP ${resp.status}).`,
        );
        return;
      }
      const updated = (await resp.json()) as { page?: EntityWikiPageItem };
      if (!mountedRef.current) return;
      setEditingFactId(null);
      setEditValueText("");
      setStatusMessage("Fact corrected with canonical revision history.");
      if (updated.page && pageSeqRef.current === reqSeq) {
        setPage(updated.page);
      } else if (pageSeqRef.current === reqSeq) {
        await loadEntityPage(targetEntityId);
      }
      await refreshSidebar(selectedCategory, searchQuery);
    } catch {
      if (mountedRef.current) {
        setError("Could not save fact edit.");
      }
    } finally {
      if (mountedRef.current) {
        setBusyFactId(null);
      }
    }
  };

  const handleConfirmForget = async (fact: EntityWikiFactItem) => {
    if (!page) return;
    const targetEntityId = page.entity_id;
    const reqSeq = ++pageSeqRef.current;
    setBusyFactId(fact.fact_id);
    setStatusMessage(null);
    setError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/memory/wiki/entities/${encodeURIComponent(targetEntityId)}/facts/${encodeURIComponent(fact.fact_id)}?expected_revision=${fact.revision}`,
        { method: "DELETE" },
      );
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(`Could not retract fact (HTTP ${resp.status}).`);
        return;
      }
      const updated = (await resp.json()) as { page?: EntityWikiPageItem };
      if (!mountedRef.current) return;
      setConfirmForgetFactId(null);
      setStatusMessage("Fact retracted from Entity Wiki.");
      if (updated.page && pageSeqRef.current === reqSeq) {
        setPage(updated.page);
      } else if (pageSeqRef.current === reqSeq) {
        await loadEntityPage(targetEntityId);
      }
      await refreshSidebar(selectedCategory, searchQuery);
    } catch {
      if (mountedRef.current) {
        setError("Could not retract fact.");
      }
    } finally {
      if (mountedRef.current) {
        setBusyFactId(null);
      }
    }
  };

  if (mobileLocked !== false) {
    return (
      <PixelFrame className="px-card" data-testid="entity-wiki-mobile-locked">
        <div className="px-muted">Entity Wiki is available on desktop and web sessions.</div>
      </PixelFrame>
    );
  }

  const displayedEdges = page ? page.neighbors : [];
  const mergedCategoryCounts =
    Object.keys(graphCategoryCounts).length > 0 ? graphCategoryCounts : categoryCounts;

  return (
    <div className="px-wiki-split" data-testid="entity-wiki-tab">
      <div className="px-sidebar-stack">
        <PixelFrame variant={FrameVariant.Gold} className="px-card">
          <div className="px-row-between">
            <h2 className="px-title">Entity Wiki</h2>
            <div className="px-row-gap">
              <div className="px-row-gap" role="tablist" aria-label="Entity Wiki View Mode">
                <PixelButton
                  role="tab"
                  aria-selected={viewMode === EntityWikiViewMode.Graph}
                  variant={
                    viewMode === EntityWikiViewMode.Graph
                      ? ButtonVariant.Primary
                      : ButtonVariant.Secondary
                  }
                  data-testid="entity-wiki-view-graph"
                  onClick={() => setViewMode(EntityWikiViewMode.Graph)}
                >
                  <span>Graph</span>
                </PixelButton>
                <PixelButton
                  role="tab"
                  aria-selected={viewMode === EntityWikiViewMode.List}
                  variant={
                    viewMode === EntityWikiViewMode.List
                      ? ButtonVariant.Primary
                      : ButtonVariant.Secondary
                  }
                  data-testid="entity-wiki-view-list"
                  onClick={() => setViewMode(EntityWikiViewMode.List)}
                >
                  <span>List</span>
                </PixelButton>
              </div>
              <PixelButton
                variant={ButtonVariant.Ghost}
                disabled={loading}
                onClick={() => void loadDirectory(selectedCategory, searchQuery, selectedEntityId)}
              >
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            </div>
          </div>

          {error ? (
            <div className="px-muted" role="alert">
              {error}
            </div>
          ) : null}
          {statusMessage ? (
            <div className="px-muted" role="status">
              {statusMessage}
            </div>
          ) : null}

          {viewMode === EntityWikiViewMode.Graph ? (
            <KnowledgeGraphCanvas
              nodes={graphNodes}
              edges={graphEdges}
              categoryCounts={mergedCategoryCounts}
              selectedCategory={selectedCategory}
              selectedEntityId={selectedEntityId}
              searchQuery={searchQuery}
              totalNodeCount={totalNodeCount}
              totalEdgeCount={totalEdgeCount}
              truncated={graphTruncated}
              loading={loading}
              error={graphError}
              onSelectNode={(entityId) => void loadEntityPage(entityId)}
              onCategoryChange={(nextCategory) => setSelectedCategory(nextCategory)}
              onSearchSubmit={(nextQuery, focusedEntityId) => {
                setSearchQuery(nextQuery);
                void loadDirectory(selectedCategory, nextQuery, focusedEntityId ?? selectedEntityId);
              }}
              onRefresh={() => void loadDirectory(selectedCategory, searchQuery, selectedEntityId)}
            />
          ) : (
            <>
              <div className="px-row-gap" role="tablist" aria-label="Entity Wiki Categories">
                <PixelButton
                  role="tab"
                  aria-selected={selectedCategory === "ALL"}
                  variant={selectedCategory === "ALL" ? ButtonVariant.Primary : ButtonVariant.Secondary}
                  onClick={() => setSelectedCategory("ALL")}
                >
                  <span>All</span>
                </PixelButton>
                {WIKI_CATEGORIES.map((category) => (
                  <PixelButton
                    key={category}
                    role="tab"
                    aria-selected={selectedCategory === category}
                    variant={selectedCategory === category ? ButtonVariant.Primary : ButtonVariant.Secondary}
                    onClick={() => setSelectedCategory(category)}
                  >
                    <span>
                      {category}
                      {typeof categoryCounts[category] === "number" ? ` (${categoryCounts[category]})` : ""}
                    </span>
                  </PixelButton>
                ))}
              </div>
              <form
                className="px-composer-row"
                onSubmit={(e: FormEvent) => {
                  e.preventDefault();
                  void loadDirectory(selectedCategory, searchQuery, selectedEntityId);
                }}
              >
                <input
                  type="search"
                  className="px-input"
                  aria-label="Filter wiki entities"
                  placeholder="Filter entities or facts..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                />
                <PixelButton type="submit" variant={ButtonVariant.Secondary}>
                  <span>Filter</span>
                </PixelButton>
              </form>
              {entities.length === 0 ? (
                <div className="px-muted">No verified entities match this category yet.</div>
              ) : (
                <ul className="px-list" data-testid="entity-wiki-list">
                  {entities.map((entity) => {
                    const isSelected = entity.entity_id === selectedEntityId;
                    return (
                      <li key={entity.entity_id} className="px-list-item">
                        <div className="px-row-between">
                          <PixelButton
                            variant={isSelected ? ButtonVariant.Primary : ButtonVariant.Ghost}
                            onClick={() => void loadEntityPage(entity.entity_id)}
                          >
                            <span>{entity.canonical_name}</span>
                          </PixelButton>
                          <div className="px-row-gap">
                            <PixelBadge tone={categoryTone(entity.category)}>{entity.category}</PixelBadge>
                            <PixelBadge tone={BadgeTone.Off}>
                              {entity.active_fact_count} fact{entity.active_fact_count === 1 ? "" : "s"}
                            </PixelBadge>
                          </div>
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          )}
        </PixelFrame>

        <PixelFrame className="px-card" data-testid="entity-wiki-neighbors">
          <h3 className="px-title">Related Entities ({displayedEdges.length})</h3>
          {displayedEdges.length === 0 ? (
            <div className="px-muted">No linked entity graph edges yet.</div>
          ) : (
            <ul className="px-list">
              {displayedEdges.map((edge) => {
                const jumpTargetId =
                  page && edge.source_entity_id === page.entity_id
                    ? edge.target_entity_id
                    : edge.source_entity_id;
                const jumpTargetName =
                  page && edge.source_entity_id === page.entity_id
                    ? edge.target_entity_name
                    : edge.source_entity_name;
                return (
                  <li
                    key={`${edge.source_entity_id}-${edge.predicate}-${edge.target_entity_id}`}
                    className="px-list-item"
                  >
                    <div className="px-row-between">
                      <span>
                        <strong>{edge.source_entity_name}</strong> · {edge.predicate} →{" "}
                        <strong>{edge.target_entity_name}</strong>
                      </span>
                      <div className="px-row-gap">
                        <PixelBadge tone={BadgeTone.Working}>
                          {edge.evidence_count} citation{edge.evidence_count === 1 ? "" : "s"}
                        </PixelBadge>
                        <PixelButton
                          variant={ButtonVariant.Ghost}
                          onClick={() => void loadEntityPage(jumpTargetId)}
                        >
                          <span>Open {jumpTargetName}</span>
                        </PixelButton>
                      </div>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </PixelFrame>
      </div>

      <div className="px-sidebar-stack">
        <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="entity-wiki-page">
          {!page ? (
            <div className="px-muted">Select an entity to inspect its cited facts and Markdown page.</div>
          ) : (
            <>
              <div className="px-row-between">
                <div>
                  <h2 className="px-title">{page.canonical_name}</h2>
                  <div className="px-row-gap">
                    <PixelBadge tone={categoryTone(page.category)}>{page.category}</PixelBadge>
                    <PixelBadge tone={BadgeTone.Off}>{page.entity_type}</PixelBadge>
                  </div>
                </div>
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  onClick={() => setShowMarkdown((prev) => !prev)}
                >
                  <span>{showMarkdown ? "Show Fact Cards" : "View Markdown"}</span>
                </PixelButton>
              </div>

              {showMarkdown ? (
                <pre className="px-msg-body" data-testid="entity-wiki-markdown">
                  {page.markdown}
                </pre>
              ) : (
                <>
                  {page.facts.length === 0 ? (
                    <div className="px-muted">No active facts on this entity.</div>
                  ) : (
                    <ul className="px-list">
                      {page.facts.map((fact) => {
                        const busy = busyFactId === fact.fact_id;
                        return (
                          <li
                            key={fact.fact_id}
                            className="px-list-item"
                            data-testid={`wiki-fact-${fact.fact_id}`}
                          >
                            <div className="px-row-between">
                              <span className="px-label">{fact.predicate}</span>
                              <div className="px-row-gap">
                                <PixelBadge tone={BadgeTone.Ready}>rev {fact.revision}</PixelBadge>
                                {fact.object_entity_name ? (
                                  <PixelBadge tone={BadgeTone.Working}>
                                    → {fact.object_entity_name}
                                  </PixelBadge>
                                ) : null}
                              </div>
                            </div>
                            <div>{fact.value_text}</div>
                            {fact.citations.map((cit, idx) => (
                              <div
                                key={`${cit.source_kind}-${cit.source_id}-${idx}`}
                                className="px-muted"
                                data-testid={`wiki-citation-${fact.fact_id}-${idx}`}
                              >
                                Source: {cit.source_kind} / {cit.source_id}
                                {cit.excerpt ? ` — "${cit.excerpt}"` : " — (operator statement)"}
                              </div>
                            ))}
                            <div className="px-row-gap">
                              <PixelButton
                                variant={ButtonVariant.Ghost}
                                disabled={busy}
                                onClick={() => {
                                  setEditingFactId(fact.fact_id);
                                  setEditValueText(fact.value_text);
                                  setConfirmForgetFactId(null);
                                }}
                              >
                                <span>Edit</span>
                              </PixelButton>
                              <PixelButton
                                variant={ButtonVariant.Danger}
                                disabled={busy}
                                onClick={() => {
                                  setConfirmForgetFactId(fact.fact_id);
                                  setEditingFactId(null);
                                }}
                              >
                                <span>Forget</span>
                              </PixelButton>
                            </div>

                            {editingFactId === fact.fact_id ? (
                              <form
                                className="px-composer-row"
                                onSubmit={(e) => void handleSaveEdit(fact, e)}
                              >
                                <input
                                  type="text"
                                  className="px-input"
                                  aria-label="Edit wiki fact value"
                                  value={editValueText}
                                  onChange={(e) => setEditValueText(e.target.value)}
                                />
                                <PixelButton
                                  type="submit"
                                  variant={ButtonVariant.Primary}
                                  disabled={busy || !editValueText.trim()}
                                >
                                  <span>Save Edit</span>
                                </PixelButton>
                                <PixelButton
                                  variant={ButtonVariant.Ghost}
                                  onClick={() => {
                                    setEditingFactId(null);
                                    setEditValueText("");
                                  }}
                                >
                                  <span>Cancel</span>
                                </PixelButton>
                              </form>
                            ) : null}

                            {confirmForgetFactId === fact.fact_id ? (
                              <div className="px-row-gap" role="alert">
                                <span className="px-muted">Retract this verified fact?</span>
                                <PixelButton
                                  variant={ButtonVariant.Danger}
                                  disabled={busy}
                                  onClick={() => void handleConfirmForget(fact)}
                                >
                                  <span>Confirm Forget</span>
                                </PixelButton>
                                <PixelButton
                                  variant={ButtonVariant.Ghost}
                                  onClick={() => setConfirmForgetFactId(null)}
                                >
                                  <span>Cancel</span>
                                </PixelButton>
                              </div>
                            ) : null}
                          </li>
                        );
                      })}
                    </ul>
                  )}

                  {page.history.length > 0 ? (
                    <details>
                      <summary className="px-label" style={{ cursor: "pointer" }}>
                        Revision History ({page.history.length})
                      </summary>
                      <ul className="px-list">
                        {page.history.map((hist) => (
                          <li key={hist.fact_id} className="px-list-item">
                            <div className="px-muted">
                              [{hist.status}] {hist.predicate}: {hist.value_text} (rev {hist.revision})
                            </div>
                          </li>
                        ))}
                      </ul>
                    </details>
                  ) : null}
                </>
              )}
            </>
          )}
        </PixelFrame>
      </div>
    </div>
  );
}
