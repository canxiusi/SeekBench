# Inspected execution artifact exports

Paid trial and review workflows export inspected copies with `ci/artifacts/export.py` before their upload steps can run. Default artifacts contain concise score/criterion summaries rather than the full analysis directory, trajectories or job configurations. Full output remains opt-in.

The exporter reads secret values from the job environment, handles common encoded forms, recognizes common credential patterns, and redacts credential-shaped JSON fields. Original measurements and provenance files are never rewritten. The export report contains counts only; it does not print matching values or filenames.

Historical-regrade archives are sealed inputs. The exporter inspects archive members recursively and keeps a clean archive byte-for-byte. If a member needs redaction, the archive is withheld rather than silently altering answers, configurations or provenance seals. An uninspectable artifact, link, traversal path, size-limit violation or malformed JSON also withholds the export. Upload steps depend on successful inspection, so an inspection failure cannot fall through to uploading the original directory.

Limits are 64 MiB per file/member, 1 GiB expanded bytes per inspected archive and three nesting levels. Archives containing symbolic/hard links are currently withheld, even if the historical-regrade archive reader could safely resolve them. These are explicit coverage limits. If a legitimate artifact exceeds them, review a bounded extension and its tests; do not bypass inspection.

This is a concrete defense against accidental credential export, not a guarantee that arbitrary model output cannot conceal a secret in a novel encoding. Full traces may also contain answers and user-provided information unrelated to credential patterns; keep full-output publication deliberate.

Free execution and historical regrade uploads also use inspected copies. The
execution workflow uses its trusted base checkout's exporter, not code from the
task pull request. Source discovery exports only its plan and citation report;
raw provider logs stay on the search host.
