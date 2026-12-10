import { render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it } from "vitest";

import { DomainStats } from "./DomainStats";

const stat = (active: number, completed: number, progress: number) => ({ active, completed, total: active + completed, progress });

describe("DomainStats", () => {
  it("shows only the domains that hold priorities, with the reported progress", () => {
    render(
      <DomainStats
        dashboard={{
          domains: { health: stat(1, 1, 50), growth: stat(2, 0, 0), influence: { active: 0, completed: 0, total: 0, progress: 0 } },
          active_count: 3,
          completed_count: 1,
          total_count: 4,
        }}
      />,
    );
    expect(screen.getByTestId("priority-domain-health")).toHaveTextContent("Health");
    expect(screen.getByTestId("priority-domain-health")).toHaveTextContent("50%");
    // A domain with priorities but none done yet still carries data.
    expect(screen.getByTestId("priority-domain-growth")).toHaveTextContent("0%");
    for (const empty of ["productivity", "performance", "influence"]) {
      expect(screen.queryByTestId(`priority-domain-${empty}`)).not.toBeInTheDocument();
    }
    expect(screen.queryByTestId("priority-domains-empty")).not.toBeInTheDocument();
    expect(screen.getByText("1/4 priorities completed")).toBeInTheDocument();
  });

  it("shows one plain line instead of five empty bars when no domain holds a priority", () => {
    render(<DomainStats dashboard={{ domains: {}, active_count: 0, completed_count: 0, total_count: 0 }} />);
    expect(screen.getByTestId("priority-domains-empty")).toHaveTextContent("No domain has a priority yet.");
    expect(screen.queryByText("0%")).not.toBeInTheDocument();
    expect(screen.queryByText(/priorities completed/)).not.toBeInTheDocument();
  });
});
