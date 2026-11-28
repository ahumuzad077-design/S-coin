# World Bank data integration

## Implementation

FraudShield now queries the public World Bank Indicators API v2 from the FastAPI backend. No World Bank connector or API credential is required; the official service documents public API access without authentication. Indicator codes and country codes are allowlisted. Responses are checked for JSON shape, requested indicator, supported country, year range, and finite numeric-or-null values before observations are stored.

The service persists indicator metadata, source information, country/year observations, observation status, per-series retrieval status, last successful synchronization, and errors in SQLite. It reuses successful series for 24 hours by default (`WORLDBANK_CACHE_SECONDS`), supports manual refresh, keeps last-good values on upstream failures, and marks such values stale. Null observations stay null and are shown as missing. The dashboard exposes latest non-missing values, historical trends, common-period country comparisons, data-source status, and CSV export. This macroeconomic context does not flow into transaction scoring.

The allowlist currently contains ten indicators:

| Code | World Bank API indicator | Notes |
|---|---|---|
| `NY.GDP.MKTP.KD.ZG` | GDP growth (annual %) | WDI |
| `NY.GDP.PCAP.CD` | GDP per capita (current US$) | WDI |
| `FP.CPI.TOTL.ZG` | Inflation, consumer prices (annual %) | WDI |
| `PA.NUS.FCRF` | Official exchange rate (LCU per US$, period average) | WDI |
| `SP.POP.TOTL` | Population, total | WDI |
| `IT.NET.USER.ZS` | Individuals using the Internet (% of population) | WDI |
| `IT.CEL.SETS.P2` | Mobile cellular subscriptions (per 100 people) | WDI |
| `FX.OWN.TOTL.ZS` | Account ownership at a financial institution or with a mobile-money-service provider (% of population ages 15+) | Metadata source organization: Global Findex Database, World Bank |
| `FX.OWN.TOTL.FE.ZS` | Account ownership at a financial institution or with a mobile-money-service provider, female (% of population ages 15+) | Global Findex Database, World Bank |
| `FX.OWN.TOTL.MA.ZS` | Account ownership at a financial institution or with a mobile-money-service provider, male (% of population ages 15+) | Global Findex Database, World Bank |

The API's indicator metadata does not supply an observation-frequency property, and often leaves the `unit` property blank while expressing units in the indicator name/definition. The app reports this faithfully rather than manufacturing a frequency or unit. The Global Findex account measure is not a standalone mobile-money-account or digital-payment-volume measure. Its series has survey-wave observations: the API returns null entries in years without an observation. Separate demographic breakdowns, other payment indicators, newer Data360 endpoints, and source-file downloads have not been added unless individually verified and integrated.

## Verified live response examples

Observed in successful public API responses during implementation on 2026-10-30 (years below are observation years, not retrieval dates):

| Country | Code | Latest non-missing observation returned | Source |
|---|---|---:|---|
| Uganda | `NY.GDP.MKTP.KD.ZG` | 2025: 6.33181157677313 | World Development Indicators |
| Uganda | `NY.GDP.PCAP.CD` | 2025: US$1,206.30450825002 | World Development Indicators |
| Uganda | `PA.NUS.FCRF` | 2025: 3,602.98994206813 UGX per US$ | World Development Indicators |
| Uganda | `IT.CEL.SETS.P2` | 2024: 83.165031466902 subscriptions per 100 people | World Development Indicators |
| Uganda | `FX.OWN.TOTL.ZS` | 2024: 72.8273757556063% of adults age 15+ | Global Findex source organization; delivered through WDI source ID 2 |
| Uganda | `FX.OWN.TOTL.FE.ZS` | 2024: 66.3670902474203% of females age 15+ | Global Findex; WDI source ID 2 |
| Uganda | `FX.OWN.TOTL.MA.ZS` | 2024: 80.2678606568995% of males age 15+ | Global Findex; WDI source ID 2 |

The live API is occasionally slow or closes requests. In one full eight-indicator refresh, four series succeeded and four timed out; this is why connectivity is reported by successful retrieval, errors are surfaced per indicator, cache freshness is visible, and a single successful series does not imply every configured indicator has fresh data. A subsequent/individual refresh can fill missing data. No value is imputed from these transient failures.

## Public references

- [World Bank Indicators API v2 documentation](https://datahelpdesk.worldbank.org/knowledgebase/articles/889392-about-the-indicators-api-documentation) — API versioning, access/authentication, and available time-series coverage.
- [World Bank indicator query documentation](https://datahelpdesk.worldbank.org/knowledgebase/articles/898599-indicator-api-queries) — query and response structure.
- [Indicator metadata for `FX.OWN.TOTL.ZS`](https://api.worldbank.org/v2/indicator/FX.OWN.TOTL.ZS?format=json) — official name, source, definition, and source organization.
- [Uganda `FX.OWN.TOTL.ZS` historical series](https://api.worldbank.org/v2/country/UGA/indicator/FX.OWN.TOTL.ZS?format=json&per_page=100&date=2010%3A2026) — live observation years and null survey-wave entries.
- [Female account-ownership metadata and Uganda series](https://api.worldbank.org/v2/indicator/FX.OWN.TOTL.FE.ZS?format=json) · [Uganda observations](https://api.worldbank.org/v2/country/UGA/indicator/FX.OWN.TOTL.FE.ZS?format=json&per_page=100&date=2010%3A2026).
- [Male account-ownership metadata and Uganda series](https://api.worldbank.org/v2/indicator/FX.OWN.TOTL.MA.ZS?format=json) · [Uganda observations](https://api.worldbank.org/v2/country/UGA/indicator/FX.OWN.TOTL.MA.ZS?format=json&per_page=100&date=2010%3A2026).
- [World Bank Global Findex](https://www.worldbank.org/en/publication/globalfindex) — survey and financial-inclusion context.
- [World Bank Data360 Global Findex dataset page](https://data360.worldbank.org/en/dataset/WB_FINDEX) — additional public Findex dataset discoverability.
