import type {SidebarsConfig} from '@docusaurus/plugin-content-docs';

const sidebars: SidebarsConfig = {
  implementationSidebar: [
    {
      type: 'category',
      label: 'Core',
      items: [
        'project-constitution',
        'current-app-guide',
        'STATUS',
        'guardian-capability-roadmap',
        {
          type: 'category',
          label: 'Architecture Decisions',
          collapsed: true,
          items: [
            'decisions/inference-only-model-providers',
            'decisions/one-gpu-serial-priority-scheduling',
            'decisions/canonical-memory-boundary',
            'decisions/gpu-core-mac-edge-topology',
            'decisions/epic-integration-branch-workflow',
            'decisions/evidence-bound-guardian-opportunities',
            'decisions/purpose-specific-openrouter-routes',
            'decisions/all-plugin-cordis-architecture',
            'decisions/bounded-iterative-repository-work',
            'decisions/repository-crash-recovery-evidence',
            'decisions/near-tee-hosted-inference-only',
            'decisions/dsh-style-plugin-structure',
            'decisions/no-local-cost-limits',
            'decisions/agent-process-sandbox',
            'decisions/agent-session-network',
            'decisions/operator-own-model-server',
            'decisions/opt-in-bundles-and-coach-service',
          ],
        },
        'docs-contract',
        'screenshot-folder-source',
        'release-next',
        'release-2026-12-09',
        'release-2026-12-01',
        'release-2026-11-23',
        'release-2026-11-19',
        'release-2026-11-17',
        'release-2026-11-15',
        'release-2026-11-14',
        'release-2026-10-07',
        'release-2026-07-04',
        'release-2026-06-30',
      ],
    },
    {
      type: 'category',
      label: 'Historical Strategy Summaries',
      collapsed: true,
      items: ['master-roadmap'],
    },
    {
      type: 'category',
      label: 'Workstreams',
      items: [
        'trust-boundaries',
        'execution-plane',
        'runtime-reliability',
        'presence-and-reach',
        'guardian-intelligence',
        'embodied-ux',
        'ecosystem-and-leverage',
      ],
    },
    {
      type: 'category',
      label: 'Maintainer Mirrors',
      collapsed: true,
      items: [
        'benchmark-status',
        'superiority-delivery',
        'world-class-strategy-delivery',
      ],
    },
  ],
};

export default sidebars;
