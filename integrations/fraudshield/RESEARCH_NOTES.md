# Fraud detection patterns reviewed for FraudStop AI

This note summarises design patterns in public descriptions of established fraud-management products and reference architectures. It is not an exhaustive audit of every product, and it does not copy proprietary algorithms.

## Two ideas selected for this prototype

### 1. Relationship / graph-based triage
Public materials from NICE Actimize, LexisNexis Risk Solutions and a Capitec/Memgraph customer story describe using relationship analytics to surface connected accounts and potential mule networks. Microsoft's reference architecture highlights cross-channel correlation and customer/device context.

**Prototype implementation:** `GET /api/network` maps synthetic customer → transaction → beneficiary relationships, identifies beneficiary identifiers linked to multiple synthetic customers, and returns evidence-bearing patterns for analyst review. A shared identifier is a lead, not proof of wrongdoing.

**Production extension:** use authorised, pseudonymised account/device/session/merchant edges; temporal graph queries; analyst feedback; privacy controls; and labelled-case evaluation.

### 2. Explainable risk rationale and false-positive discipline
Established vendors describe combining transaction, device, behavioural and network context rather than relying only on amount thresholds. NIST's AI Risk Management Framework provides guidance for managing risks across design, deployment and evaluation.

**Prototype implementation:** keep every score contribution visible, record human review decisions, and state clearly that the current score is a deterministic demonstration rule—not a calibrated probability. A customer-specific baseline and false-positive monitoring should be added only after authorised history and reliable outcome labels are available.

## Public references
- [Microsoft Learn: Fraud detection architecture](https://learn.microsoft.com/en-us/fabric/real-time-intelligence/architectures/fraud-detection) — event ingestion, cross-channel enrichment, velocity patterns, scoring and analyst dashboards.
- [NIST AI Risk Management Framework](https://www.nist.gov/itl/ai-risk-management-framework) — trustworthy AI and risk management.
- [Featurespace](https://www.featurespace.com/) — public overview of behavioural modelling and transaction monitoring.
- [Feedzai](https://www.feedzai.com/fraud/) — multidimensional analytics across transaction, behavioural, device and network signals.
- [LexisNexis Risk Solutions: Mule account detection](https://risk.lexisnexis.com/global/en/insights-resources/case-study/financial-institution-uplift-detection-money-mule-accounts) — public case study of linking accounts using device, location and behaviour.
- [Capitec graph-powered fraud scoring (Memgraph)](https://memgraph.com/customer-stories/capitec-graph-machine-learning-fraud-detection) — graph-derived features and connected-entity analysis.

## Limitations
Vendor case studies are vendor-published and reported results are not independent benchmarks for this project. FraudStop AI has no bank integration, no real customer data, no trained model and no validated detection accuracy. It must not make autonomous blocking or guilt decisions.
