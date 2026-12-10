import { useEffect, useRef, useState } from "react";
import { OWN_SERVER_WORDED_CODES, ownServerCodeText } from "../../lib/modelFabric";
import type { OwnServerEmbeddingIndexStatus, OwnServerSlotStatus } from "../../lib/modelFabric";
import { postOwnServerReindexCancel, postOwnServerReindexStart } from "../../lib/ownServerActions";
import { settingsActionClass, settingsLinkClass } from "./settingsLayout";

/**
 * ADR-040 PR 4: re-indexing memory into the own server's vector namespace.
 * It never starts by itself: the operator starts it with a tick that names
 * the destination (never pre-ticked, bound to that destination). The run is
 * checkpointed: Cancel stops it, and starting again resumes. Until the index
 * is complete, memory search matches words, not meaning. Reading this status
 * never contacts the server.
 */

const inputClass = "min-w-0 border border-retro-text/20 bg-retro-bg px-1 py-0.5 text-[10px] text-retro-text disabled:opacity-40";
const TEST_CODES = new Set(["own_server_embedding_test_required"]);
/** A stop the panel has no wording for: never the raw code (which could name another provider). */
const REINDEX_FALLBACK = "The re-index stopped. Start it again to resume.";
/** Request failures, worded for a re-index (the slot-wide wording offers NEAR AI, which does not fit here). */
const REINDEX_STOPS: Record<string, string> = {
  own_server_unreachable: "{server} did not answer, so the re-index stopped. Start it again when the server is running.",
  own_server_transport_failed: "{server} did not answer, so the re-index stopped. Start it again when the server is running.",
  own_server_timeout: "{server} did not answer in time, so the re-index stopped. Start it again to resume.",
  // Shared stops (not own-server codes), worded for this re-index only.
  operator_cancelled: "You cancelled the re-index into {server_lower}. Start it again to resume.",
  embedding_space_changed: "The memory search setup for {server_lower} changed during the re-index. Start it again.",
  embedding_binding_changed: "The memory search setup for {server_lower} changed during a request. Start the re-index again.",
  remote_inference_uncertain: "Seraph could not tell whether {server_lower} finished a request; it is not repeated. Start the re-index again.",
};

function readable(value: string | null | undefined): string { return (value ?? "").replace(/_/g, " "); }

function itemsField(value: string, max: number): number | null {
  if (!/^\d+$/.test(value.trim())) return null;
  const number = Number(value.trim());
  return Number.isSafeInteger(number) && number >= 1 && number <= max ? number : null;
}

interface Props {
  index: OwnServerEmbeddingIndexStatus | null;
  /** The saved embedding slot on the own server. */
  slot: OwnServerSlotStatus | null;
  revision: number | undefined;
  /** The panel is busy, stale or unreadable: nothing can start. */
  disabled: boolean;
  /** Completed panel actions; a tick given before the latest one is void. */
  runs: number;
  host: string | null;
  /** The panel's action runner: shows progress and failures, then re-reads settings. */
  run: (text: string, body: () => Promise<void>) => void;
}

export function OwnServerEmbeddingIndex({ index, slot, revision, disabled, runs, host, run }: Props) {
  const maxAllowed = index?.max_items ?? 10_000;
  const [maxItems, setMaxItems] = useState(String(Math.min(1000, maxAllowed)));
  const [ackFor, setAckFor] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  const destination = index?.destination ?? null;
  const job = index?.job ?? null;
  const live = Boolean(job && job.live && job.status === "running");
  const items = itemsField(maxItems, maxAllowed);
  /** The tick belongs to exactly this destination, revision and run size; anything else un-ticks it in the same render. */
  const ackKey = JSON.stringify([revision ?? null, destination?.id ?? null, destination?.label ?? null, maxItems, runs]);
  const acknowledged = destination !== null && ackFor === ackKey;
  const slotReady = Boolean(slot && slot.status === "ready" && slot.consent_current);
  const resumable = job !== null && job.status !== "succeeded" && !live;
  const canStart = !disabled && Number.isSafeInteger(revision) && destination !== null && acknowledged && items !== null && slotReady && !live;
  const canCancel = !disabled && job !== null && (live || job.status === "running" || job.status === "interrupted");

  const blocker = live ? null
    : destination === null ? "Seraph can't say where memory text would go, so re-indexing stays off. Reload Settings → Model."
    : !slotReady ? (slot && TEST_CODES.has(slot.reason_code ?? "") ? "Run Test for memory search first, so Seraph knows the size of its vectors."
      : "Memory search on your own server must be ready before re-indexing.")
    : items === null ? `Memories to index: 1–${maxAllowed.toLocaleString("en-US")}.`
    : !acknowledged ? "Tick the box above to allow it."
    : null;

  function start() {
    if (!canStart || revision === undefined || destination === null || items === null) return;
    const destinationId = destination.id;
    setMessage(null);
    run(resumable ? "Resuming the re-index…" : "Starting the re-index…", async () => {
      await postOwnServerReindexStart({ revision, maxItems: items, destinationId });
      if (mounted.current) setMessage("Re-index started at background priority, after chat. Progress shows here; Cancel stops it and starting again resumes.");
    });
  }

  function cancel() {
    if (!canCancel || job === null) return;
    const jobId = job.job_id;
    setMessage(null);
    run("Cancelling the re-index…", async () => {
      await postOwnServerReindexCancel(jobId);
      if (mounted.current) setMessage("Re-index cancelled. Start it again to resume where it stopped.");
    });
  }

  const semantic = index?.recall_mode === "semantic" && index.index_complete;
  const server = host ? `Your own server at ${host}` : "Your own server";
  const jobReason = !job?.reason_code ? null
    : REINDEX_STOPS[job.reason_code] ? REINDEX_STOPS[job.reason_code].replace("{server}", server)
      .replace("{server_lower}", server.charAt(0).toLowerCase() + server.slice(1))
    : OWN_SERVER_WORDED_CODES.includes(job.reason_code) || job.reason_code.startsWith("own_server_")
      ? ownServerCodeText(job.reason_code, host) : REINDEX_FALLBACK;

  return (
    <div className="flex flex-col gap-1 border-t border-retro-text/10 pt-2" data-testid="own-server-reindex" aria-label="Memory re-index on your own server" role="group">
      <p className="font-bold">Memory re-index</p>
      <p role="note" data-testid="own-server-recall">{semantic
        ? `Recall: by meaning, using vectors from your own server${index?.measured_dimension ? ` (${index.measured_dimension} numbers each)` : ""}.`
        : "Recall: memory search matches words, not meaning, until the re-index on your own server completes."}</p>
      {!semantic && index?.notice && <p className="text-retro-text/60">{index.notice}</p>}
      {job && (
        <p role="status" aria-label="Re-index progress" data-testid="own-server-reindex-progress">
          {`Re-index ${readable(job.status)}: ${job.indexed_items} of ${job.planned_items ?? "?"} memories indexed in ${job.batches} batch${job.batches === 1 ? "" : "es"}, ${job.skipped_existing} already current`}
          {job.oversize_items > 0 ? `, ${job.oversize_items} too long to index` : ""}.
          {jobReason ? ` ${jobReason}` : ""}
        </p>
      )}
      {!index && <p className="text-retro-text/60">Seraph has no re-index status for your own server yet. Reload Settings → Model.</p>}

      {!live && (
        <>
          <label className="flex flex-col gap-1">Memories to index this run
            <input className={inputClass + " w-32"} inputMode="numeric" aria-label="Memories to index this run" value={maxItems}
              disabled={disabled} aria-invalid={items === null} onChange={event => setMaxItems(event.target.value)} />
          </label>
          {destination && (
            <label className="flex items-start gap-2" data-testid="own-server-reindex-consent">
              <input type="checkbox" aria-label={`${destination.label}. I allow re-indexing my memories there.`} checked={acknowledged}
                disabled={disabled} onChange={event => setAckFor(event.target.checked ? ackKey : null)} />
              <span><strong>{destination.label}.</strong> Re-indexing sends the text of your existing memories to {destination.host} in batches, at background priority. Seraph can't see what the server does with it. It never starts by itself.</span>
            </label>
          )}
        </>
      )}
      <div className="flex flex-wrap items-center gap-3">
        {!live && (
          <button type="button" className={settingsActionClass} disabled={!canStart} onClick={start}>
            {resumable ? "Resume re-index" : "Start re-index"}
          </button>
        )}
        {job && (live || job.status === "running" || job.status === "interrupted") && (
          <button type="button" className={settingsLinkClass} disabled={!canCancel} onClick={cancel}>Cancel re-index</button>
        )}
      </div>
      {blocker && <p className="text-retro-text/70" data-testid="own-server-reindex-blocker">{blocker}</p>}
      {message && <p role="status" data-testid="own-server-reindex-message">{message}</p>}
    </div>
  );
}
