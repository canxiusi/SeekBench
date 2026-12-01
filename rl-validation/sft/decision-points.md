# When does a 14B model call search?

On three held-out SDK upgrades, the base model chose search first in 0 of 104 continuations from points where a reference agent had searched. A short retrieval hint raised that count to 29. A search-focused adapter trained for five epochs produced 39, 40 and 44 first-search actions across three training seeds. At the *start* of those tasks, the same three adapters chose search only 1–3 times per 104 continuations.

These are historical aggregate readings transcribed from the experiment log. The local release source contains the summary tables and SFT input variants. The individual GPU probe responses were unavailable for independent rescoring. The [end-to-end report](README.md) separately measures the final code on 108 actual attempts and covers the base, v1 and v2 models. End-to-end performance for the five-epoch adapter remains unmeasured in these materials.

## How the probe works

The evaluator takes the conversation prefix preceding the first configured search call in each successful reference trajectory. It samples the model's next action eight times per prefix at temperature 0.6. The primary held-out set contains 13 prefixes across three tasks, giving 104 draws. These are repeated samples from 13 contexts. The evaluator classifies the first parsed tool call as search, direct fetch or another tool. A completion with no parsed call receives its own category. The [probe implementation](../code/train/selfhost/sft_decision_eval.py) also supports sampling at task start, masking version strings, adding a system hint and sampling after a reference search result.

## Controls and ablations

The [context inventory](decision-contexts.csv) was reconstructed from the archived held-out reference input. Nine prefixes came from asyncpg, three from Hono and one from Stripe. A change on asyncpg can therefore dominate the overall rate. Each row gives the number of preceding messages and their SHA-256 fingerprint, computed over the prefix serialized as UTF-8 JSON with sorted keys, compact separators and unescaped Unicode. The four v2–v5 reference files were byte-identical (SHA-256 `6cf9609f9772583272e81ffdd1008189bcd2644e128edc6329063863c2d1ca09`).

| Evaluation condition | First search at the reference decision / 104 | First search at task start / 104 |
|---|---:|---:|
| Base, original prompt | 0 | 0 |
| Base, hint to search when local knowledge may be stale | 29 | 0 |
| Five-epoch adapter, seed 3407 | 44 | 2 |
| Same adapter, retrieval hint | 47 | 7 |
| Same recipe, seed 11 | 40 | 1 |
| Same recipe, seed 22 | 39 | 3 |

The following comparisons used a five-epoch schedule. Training on 33 search turns yielded a mean of 41 first-search actions per 104 held-out draws across the three seeds. A control trained on 33 randomly selected non-search turns yielded 7. Training on subsets of 8 or 17 search turns yielded 3 and 12 respectively. Only the full search-turn condition has three seeds in the log.

| Epochs on the v5 data | First search at the reference decision / 104 | At task start / 104 | With version strings masked / 104 | Validation loss |
|---|---:|---:|---:|---:|
| Base | 0 | 0 | 1 | 1.665 |
| 3 | 20 | 0 | 12 | 1.419 |
| 5 | 44 | 2 | 38 | 1.407 |
| 8 | 72 | 12 | 57 | 1.421 |

The eight-epoch model searched more often in both contexts. Removing visible version strings reduced the five-epoch model's search count from 44 to 38. On 28 reference decisions drawn from **training** tasks (224 draws), the base and five-epoch models chose search 57 and 159 times. Task selection matters when comparing these rates.

## Reading the data

The [aggregate CSV](decision-points.csv) covers 18 indexed configurations and follow-up controls. It has one row per reported measurement. Repeated readings appear under their source log sections. In particular the early v2 pilot recorded 5/104, while the subsequent sweep recorded 4/104. At generation caps of 6,144 and 8,192 tokens, v4 recorded 12 and 13 respectively. Some sections summarize the same runs. Use a matching protocol and section for each comparison.

- `source_section` identifies the historical log section. `contexts × draws_per_context` gives the denominator. Empty cells identify fields the corresponding table did not report.
- `heldout-decision` uses the reference search point. `task-start` uses the initial problem. `masked-versions` changes the visible version strings. `training-decision` uses prefixes from training tasks. The recorded `after-first-search` condition covers the base model only.
- The epoch and learning-rate sweeps (`e1`, `e3`, `lr5e5`, `lr2e4`) vary the v2 recipe. `v1data` uses the earlier 1105b input. v3 serializes parallel calls; v4 trains on annotated search turns. v5 and v6a limit the annotation length to 3,000 and 1,500 characters respectively.
- v6b and v7 train on the v5 input for five and eight epochs. The `-s11` and `-s22` suffixes identify additional training seeds. `vrand` uses the non-search control; `q25` and `q50` use subsets of the v5 search turns. The [input inventory](training-inputs.csv) gives measured sizes and fingerprints.

The source log also describes a review of 165 historical demonstration trajectories. It records 152 problem statements mentioning an upgrade and 102 specifying both versions. Of the 139 trajectories that used search, 77 had a recent error, deprecation or version mismatch in the preceding three tool results. This concentration of version-related clues limits what the probe establishes about search decisions in other domains.
