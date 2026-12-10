const DOMAIN_LABELS: Record<string, string> = {
  productivity: "Productivity",
  performance: "Performance",
  health: "Health",
  influence: "Influence",
  growth: "Growth",
};

const DOMAIN_ORDER = ["productivity", "performance", "health", "influence", "growth"];

interface DomainStat {
  active: number;
  completed: number;
  total: number;
  progress: number;
}

interface Props {
  dashboard: {
    domains: Record<string, DomainStat>;
    active_count: number;
    completed_count: number;
    total_count: number;
  };
}

export function DomainStats({ dashboard }: Props) {
  // Display only: the dashboard numbers are used exactly as the API reports them.
  // A domain carries data only when at least one priority is filed under it.
  const shown = DOMAIN_ORDER.flatMap((domain) => {
    const stat = dashboard.domains[domain];
    return stat && stat.total > 0 ? [{ domain, progress: stat.progress }] : [];
  });

  return (
    <div className="px-1" data-testid="priority-domains">
      <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-2">
        Priority Domains
      </div>
      {shown.length === 0 ? (
        <p className="ui-muted m-0" data-testid="priority-domains-empty">
          No domain has a priority yet.
        </p>
      ) : (
        <div className="cockpit-domain-stack">
          {shown.map(({ domain, progress }) => {
            const label = DOMAIN_LABELS[domain] ?? domain;

            return (
              <div key={domain} className="cockpit-domain-row" data-testid={`priority-domain-${domain}`}>
                <span className="cockpit-domain-label" title={label}>{label}</span>
                <div className="cockpit-domain-bar">
                  <div className="cockpit-domain-fill" style={{ width: `${progress}%` }} />
                </div>
                <span className="cockpit-domain-value">{progress}%</span>
              </div>
            );
          })}
        </div>
      )}
      {dashboard.total_count > 0 && (
        <div className="mt-1 text-[10px] text-retro-text/40 text-center">
          {dashboard.completed_count}/{dashboard.total_count} priorities completed
        </div>
      )}
    </div>
  );
}
