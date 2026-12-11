import type { CoachEvidenceSource, CoachTurnWorkEvidence } from "../../lib/coachJournal";

const labels: Record<CoachEvidenceSource, string> = {
  goals: "Goals and programme follow-through",
  work: "Work board",
  daily_briefing: "Daily briefing",
  end_of_day_report: "End-of-day report",
  calendar: "Calendar busy time",
};
const headings = {
  principle_outcome: "Work evidence for this principle",
  decision_review: "Work evidence for this decision",
  reflection: "Work evidence for reflection",
};

export function CoachWorkEvidence({ evidence }: { evidence?: CoachTurnWorkEvidence }) {
  if (!evidence?.sources.length) return null;
  return (
    <details className="coach-work-evidence">
      <summary>{headings[evidence.purpose]}</summary>
      <dl>
        {evidence.sources.map(({ source, observed_at, facts }) => {
          const observed = observed_at ? new Date(observed_at) : null;
          return (
            <div key={source}>
              <dt>{labels[source]}</dt>
              {observed && !Number.isNaN(observed.valueOf()) && (
                <dd><time dateTime={observed_at ?? undefined}>{observed.toLocaleDateString()}</time></dd>
              )}
              {facts.map(({ label, count }) => <dd key={label}>{label} · {count}</dd>)}
            </div>
          );
        })}
      </dl>
      {evidence.purpose === "reflection" && (
        <p>Tell Coach if you want to log a reflection about this.</p>
      )}
    </details>
  );
}
