// Verified browser result and calendar preparation previews of the cockpit
// inspector (#1516): split out of CockpitView as one component. Behaviour and DOM
// are unchanged.
import { RelatedSourcesReview } from "./ConnectionSyncPanel";
import type { BoardBrowserResultPreview, BoardCalendarResultPreview } from "./boardBoundResults";

export interface VerifiedResultPreviewProps {
  browserResult: BoardBrowserResultPreview | null;
  browserResultRequested: boolean;
  calendarResult: BoardCalendarResultPreview | null;
  calendarResultRequested: boolean;
  ownerPrincipalId: string | null;
  ownerSessionId: string | null;
}

export function VerifiedResultPreview({
  browserResult,
  browserResultRequested,
  calendarResult,
  calendarResultRequested,
  ownerPrincipalId,
  ownerSessionId,
}: VerifiedResultPreviewProps) {
  return (
    <>
      {browserResultRequested && (
                  <section className="cockpit-inspector-stack" aria-label="Verified browser result preview">
                    {browserResult ? (
                      <>
                        <div className="cockpit-inspector-stack-row">
                          <div className="cockpit-key">browser result</div>
                          <div className="cockpit-value">verified extraction readback</div>
                          <div className="cockpit-value">
                            requests {browserResult.request_count ?? "unavailable"}
                          </div>
                        </div>
                        <section className="cockpit-inspector-stack-row" aria-label="Verified browser result extracts">
                          <div className="cockpit-key">extracts</div>
                          {browserResult.extracts.length > 0 ? browserResult.extracts.map((extract, index) => (
                            <div key={`browser-extract:${index}:${extract.action_index}`} className="cockpit-inspector-detail">
                              <div className="cockpit-value">
                                extract {index + 1} · action {extract.action_index + 1}
                                {extract.attribute ? ` · attribute ${extract.attribute}` : " · page text"}
                              </div>
                              <pre className="cockpit-inspector-value">{extract.value}</pre>
                            </div>
                          )) : (
                            <div className="cockpit-value">No extracted values.</div>
                          )}
                        </section>
                        <section className="cockpit-inspector-stack-row" aria-label="Verified browser result checks">
                          <div className="cockpit-key">checks</div>
                          {browserResult.checks.length > 0 ? browserResult.checks.map((check, index) => (
                            <div key={`browser-check:${index}:${check.kind}`} className="cockpit-value">
                              check {index + 1} · {check.kind} · {check.passed ? "passed" : "failed"}
                              {check.actual_digest ? ` · actual ${check.actual_digest}` : ""}
                            </div>
                          )) : (
                            <div className="cockpit-value">No checks recorded.</div>
                          )}
                        </section>
                      </>
                    ) : (
                      <div
                        className="cockpit-feedback-status"
                        role="status"
                        aria-label="Browser result preview unavailable; verified artifact metadata remains available."
                      >
                        Browser result preview unavailable; verified artifact metadata remains available. Refresh task evidence and retry.
                      </div>
                    )}
                  </section>
      )}
      {calendarResultRequested && (
                  <section className="cockpit-inspector-stack" aria-label="Verified calendar preparation result">
                    {calendarResult ? (
                      <>
                        <div className="cockpit-inspector-stack-row">
                          <div className="cockpit-key">calendar result</div>
                          <div className="cockpit-value">verified preparation readback</div>
                          <div className="cockpit-value">event binding {calendarResult.event_key} · revision {calendarResult.event_revision}</div>
                        </div>
                        <section className="cockpit-inspector-stack-row" aria-label="Verified calendar preparation text">
                          <div className="cockpit-key">summary</div>
                          <pre className="cockpit-inspector-value whitespace-pre-wrap">{calendarResult.summary}</pre>
                          {calendarResult.related_sources && <RelatedSourcesReview related={calendarResult.related_sources} ownerPrincipalId={ownerPrincipalId} ownerSessionId={ownerSessionId} />}
                          {(["agenda", "questions", "risks", "preparation_steps"] as const).map((field) => (
                            <div key={field} className="cockpit-inspector-detail">
                              <div className="cockpit-key">{field.replace(/_/g, " ")}</div>
                              {calendarResult[field].length > 0 ? calendarResult[field].map((item, index) => <pre key={`${field}:${index}`} className="cockpit-inspector-value whitespace-pre-wrap">{item}</pre>) : <div className="cockpit-value">None recorded.</div>}
                            </div>
                          ))}
                        </section>
                      </>
                    ) : (
                      <div className="cockpit-feedback-status" role="status" aria-label="Calendar result preview unavailable; verified artifact metadata remains available.">
                        Calendar preparation preview unavailable; verified artifact metadata remains available. Refresh task evidence and retry.
                      </div>
                    )}
                  </section>
      )}
    </>
  );
}
