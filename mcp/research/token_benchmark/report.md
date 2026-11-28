# Token benchmark — MCP vs raw data + skill text

Generated: 2026-11-28T17:19:24.147216+00:00 (mode: `offline`)
Estimator: `chars/4.0`

## Per-scenario context cost

| Scenario | MCP payload | Raw data | Skill text | Baseline | Savings | Savings % |
|---|---:|---:|---:|---:|---:|---:|
| analyze_stock ⚠ | 967 | 0 | 0 | 0 | -967 | 0.0% |
| scan_market ⚠ | 1,109 | 0 | 0 | 0 | -1,109 | 0.0% |
| bali_signals ⚠ | 224 | 3,486 | 0 | 3,486 | 3,262 | 93.6% |

## Fixed schema tax (per session)

- Tools: **22**
- Descriptions: **1,482** tokens
- With input schemas only: **4,517** tokens
- With input + output schemas: **19,408** tokens
- Break-even over measured calls: **50** calls

## Method

1. Call each tool through the real FastMCP client (`--record` saves the payload).
2. Serialise the same tickers' last 252 OHLCV bars compactly as the raw-data baseline.
3. Add the SKILL.md files that describe the framework the tool implements.
4. Count tool definitions from `tools/list` for the per-session schema tax.

## Limitations

- Token counts are estimated as len(text)/4, not tokenizer-exact.
- Raw-data baseline covers OHLCV bars; fundamentals/news are excluded, so savings are conservative.
- Model reasoning, retries and multi-turn overhead are not counted.
- Schema tax is paid per session; it is amortised over tool calls, not per call.
- Clients that omit outputSchema from the prompt pay only the input-schema tax.
