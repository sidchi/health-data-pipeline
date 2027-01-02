# ADR 0005: Write narratives from a template, with the LLM opt-in

## Status

Accepted. Recorded on 2027-01-02, after the code was written.

## Context

The weekly report has a short plain-language paragraph. A language model writes nicer prose than
fixed sentences, but it can invent figures, its output changes between runs, and using a hosted one
sends health-derived numbers to a third party.

## Decision

The deterministic `TemplateNarrator` is the default. `--narrative llm` on the insights job opts in to
`LLMNarrator` (`health_pipeline/insights/narrative.py`), which:

* sends only the weekly summary: aggregates, plus each flagged reading with its date and value.
  No raw records, profile or ids;
* checks that every number written in digits matches a number in those facts, after rounding;
* falls back to the template on an API error, a timeout, an empty reply or an ungrounded number.

`python -m health_pipeline.run` offers only the template.

## Consequences

* The default job is offline, and re-running it writes identical files.
* A model failure costs prose quality, not the report. A missing API key is a configuration error
  and does stop the job.
* The grounding check is a guard against invented figures, **not** a proof the text is true:
  * signs are ignored, so "up 8.1" passes when the value fell by 8.1;
  * a real number attached to the wrong metric or day passes;
  * numbers spelled out in words ("thirty percent") are not seen;
  * any digits in the facts count, including those in dates and the week label.
* Some fair phrasings are rejected, such as a difference the model computed itself.

## Alternatives considered

* **LLM by default.** Costs money, is not reproducible and shares data without being asked.
* **No LLM at all.** Simplest and safest; the opt-in keeps the choice with the wearer.
* **Structured output with a value per claim.** Would catch wrong attribution and sign errors, at the
  cost of a schema and a renderer. This is the next step if the narrative ever drives a decision.

## Enforced by

* `tests/test_insights.py::test_llm_narrative_is_used_when_grounded`
* `tests/test_insights.py::test_llm_narrative_falls_back_to_template`
* `tests/test_insights.py::test_llm_prompt_holds_only_aggregates`
* `tests/test_insights.py::test_llm_prompt_includes_flagged_readings`
* `tests/test_insights.py::test_grounding_check_known_limits`
* `tests/test_insights.py::test_cli_llm_without_key_fails_cleanly`
