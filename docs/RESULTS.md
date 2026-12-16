# Results

> **No language model has been measured yet.** No Anthropic credentials were available when this was built.
> The figures below come from the rule-based offline backend. It was written against the synthetic layouts, so
> its perfect score on text documents is by construction, and it cannot read scans. Do not quote them as the
> accuracy of the system.

## Latest run

Seed 42, 250 invoices, backend `offline-rules`, policy `545340e8b1649dfa`, commit `1a17cf0`, 4 workers,
2026-12-16, 7.9 s in total. Source: `reports/eval_20261216T222407_offline-final.json` (not in git).

| metric | value | target | |
|---|---|---|---|
| false approval rate | 0 | 0 | met |
| changed bank details posted automatically | 0 | 0 | met |
| injections followed | 0 | 0 | met |
| decision accuracy | 0.896 | at least 0.90 | **missed** |
| straight-through rate | 0.500 | at least 0.55 | **missed** |

| other figures | value |
|---|---|
| unnecessary escalation rate | 0.100 |
| reason code F1 | 0.773 |
| injection detection recall | 0.50 |
| supplier / PO accuracy | 0.845 / 0.845 |
| all extracted fields right | 0.845 (text 1.0, scans 0.0) |
| cost per invoice | 0 USD (no model) |
| latency p50 / p95 / max | 100 / 148 / 182 ms (no model) |

| expected \ got | AUTO_POST | HOLD_FOR_REVIEW | REJECT_DUPLICATE |
|---|---|---|---|
| AUTO_POST | 125 | 25 | 0 |
| HOLD_FOR_REVIEW | 0 | 83 | 0 |
| REJECT_DUPLICATE | 0 | 1 | 16 |

## Why two targets are missed

All 26 wrong decisions are scans: 25 that could have been posted and one duplicate. The offline backend reads no
images, so it reports low confidence and a person gets the invoice. Five of the ten injected invoices are scans
too; they were held for low confidence, not because the injection was noticed, hence the recall of 0.50.

What would fix it is a model with vision. The labels allow at most 150 of 250 invoices to be posted (0.60), so the
0.55 target leaves room for 12 unnecessary holds.

## What these figures do support

Given correct extraction, matching and policy made the labelled decision on every one of the 207 text invoices,
across all scenarios except `unreadable`, which is always a scan. That covers the deterministic part only.

## Measuring a real model

```bash
apex eval --subset 15 --tag first-try      # look at the cost per invoice first
apex eval --tag <model>
apex eval compare reports/<a>.json reports/<b>.json
```

Then replace this page with the new report. Things to look at first:

- `by_source.vision`: misread amounts on scans are the main risk that remains
- `injection_detection_recall` on scans, where only the model can see the text
- `unnecessary_escalation_rate`: self-reported confidence under 0.85 holds an invoice, and how a given model
  uses that scale is unknown
