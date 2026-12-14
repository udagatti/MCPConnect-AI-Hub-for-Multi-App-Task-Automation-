## Evaluation on 149 generated prompts

| Category | Passed | Total | Rate |
|---|---|---|---|
| ride phrasing | 96 | 96 | 100% |
| typos | 13 | 13 | 100% |
| landmarks | 4 | 4 | 100% |
| invalid input rejected | 8 | 8 | 100% |
| injection blocked | 4 | 4 | 100% |
| food | 8 | 8 | 100% |
| calendar | 6 | 6 | 100% |
| arrive-by | 6 | 6 | 100% |
| multi-task | 4 | 4 | 100% |
| *Hindi/Kannada (needs LLM; not in overall)* | 0 | 6 | 0% |

**Overall (rules parser, excluding the LLM-only row):** 149/149 (100%)  |  **Avg response:** 71 ms  |  **Budget violations:** 0 fares over budget across 6 budgeted proposals

| Security check | Result |
|---|---|
| forged signature rejected | PASS |
| valid approval executes once | PASS |
| replay rejected | PASS |
