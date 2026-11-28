# Dark signal-terminal redesign

## Concept

The dashboard uses an original dark, technical visual language rather than copying a single product screen. Ink-black navigation and layered slate panels establish a calm workspace; a restrained grid and radial light give it an instrument-panel character. Cyan, lime, violet, and amber accents distinguish actual series, while retrieval states remain explicit in text as well as color. Monospaced micro-labels are reserved for codes, timestamps, and provenance so the main content stays readable.

## Design decisions

The overview leads with source connection state, four latest-observation cards, a historical chart, and a compact source-integrity panel. A separate country profile and data-source view provide drill-down without crowding the landing screen. Layered dark values and fine borders avoid large pure-black blocks, while accent colors are limited to actual series, active navigation, and clear status cues. Hover, keyboard-focus, and reduced-motion states are supported; the small-screen layout turns the sidebar into horizontal navigation and reflows cards without page-level horizontal scrolling. No external font dependency was introduced.

The visualization layer stays strict about evidence. Metric sparklines use only returned World Bank records. Historical charts place observations on actual calendar-year spacing and connect values only across consecutive observed years. Missing or nonconsecutive years remain visual gaps; there is no area fill, generated series, or replacement value. The overview keeps latest value, observation year, source, sync state, and retrieval time in view, while longer measurement definitions and organization lineage are available through native keyboard-accessible disclosure panels.

Transaction and scoring connectors continue to display as not connected. Public country statistics remain context only; they are not presented as fraud evidence or individual risk scores.

## Reference sources

The implementation adapts general interaction and visual principles from these public product references; it does not reuse their screens or assets:

- [Grafana dashboard best practices](https://grafana.com/docs/grafana/latest/visualizations/dashboards/build-dashboards/best-practices/) — consistent panel organization, focused dashboards, and purposeful visualization choices.
- [Elastic Security overview dashboard](https://www.elastic.co/docs/solutions/security/dashboards/overview-dashboard) — a high-level status view with drill-down into supporting information.
- [Datadog dark mode](https://www.datadoghq.com/blog/introducing-datadog-darkmode/) — dark surfaces designed for legible charts and differentiated color use.

## Verification

Final screenshots were captured from the running application at 1440px desktop and 390px mobile widths. The browser check verified four observation-backed overview sparklines, all ten configured country series, the metadata disclosures, zero console errors, and no page-level horizontal overflow. The full backend suite and JavaScript syntax check passed before the screenshots were refreshed.
