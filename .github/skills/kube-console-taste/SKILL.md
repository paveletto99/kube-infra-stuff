---
name: kube-console-taste
description: >-
  Design, implement, or review UI in kube-infra-stuff using its measured dark
  infrastructure-console taste. Use for Kubernetes resource tables, controller
  settings, cluster navigation, observability dashboards, or requests to follow
  the Oxide-inspired console style. Read the repo's live taste canvas before
  frontend work; leave Rust, Terraform, and cluster operations outside this skill.
---

# Kube Console Taste

Build this repo's interfaces from examples, not a generic dark-dashboard theme.
The authoritative visual system is `taste/oxide-console/index.html` at the
repository root. Resolve that path from the root, not the skill directory.

## 1. Establish the task

1. Read the relevant repo guidance and inspect the target interface and its tests.
2. Identify whether the request is implementation, visual review, or canvas
   refinement. Apply this skill to UI only.
3. Reuse the target's stack and component conventions. The root project is a
   Rust Kubernetes controller with infrastructure examples, not a frontend
   scaffold. For a standalone preview, use plain HTML/CSS/JS; obtain approval
   before introducing an application framework or production dependency.

Complete this step when the target files, UI behavior, and verification method
are identified. Keep deployments, infrastructure changes, and live cluster
mutations outside a UI request.

## 2. Read the taste

Read the canvas's two `:root` blocks and its header, then these template IDs:

| Always read | Read when needed |
| --- | --- |
| `palette`, `fonts`, `type-scale`, `signature`, `application` | `primary-button`, `navigation`, `resource-table`, `notice`, `command-launcher`, `surfaces` |

Open the canvas to inspect the examples when browser access exists. Use
`index.html?solo=<id>` for a piece at its original CSS size. The `source` piece is
a private comparison reference, not reusable application content.

For provenance, state evidence, mobile behavior, and font licensing, read
[references/source-notes.md](references/source-notes.md). Consult it whenever a
request extends beyond an element demonstrated in the canvas.

Complete this step when every needed element has a matching example, or its
absence is explicitly acknowledged. Use `application` as the precedent where
the source has no corresponding element.

## 3. Build or review

- Copy the `--taste-*` values block unchanged. Reuse the relevant piece's CSS;
  map it into existing component APIs instead of importing the canvas runtime.
- Hold all six numbered header rules and its Avoid list. Keep OKLCH as the
  source of truth; palette hex labels are sRGB previews.
- Use the documented open-license font swaps. Load them once through the
  target's existing font mechanism. Preserve declared fallbacks and report
  differences if fonts cannot load.
- Write original, concise infrastructure copy. Use repository domain terms:
  namespace, controller, cluster, workload, reconciliation, telemetry.
  Treat examples as illustrative, not evidence of a backend feature.
- Draw original small icons in CSS or SVG, aligned to the source's scale.
  Keep source branding, words, and pictures confined to the whole reference
  screenshot in its isolated comparison piece; keep shipped UI content original.
  Never link or copy the source's proprietary font files.
- Implement the requested behavior with semantic controls, real disabled
  states, accessible names, keyboard focus, and associated form labels.
  The canvas's application saves only a local demonstration, not cluster state.
- Preserve stationary press states and fill-only hover. Used source states
  justify motion; unused CSS keyframes do not. Honor reduced motion.
- On narrow screens, preserve type/control sizes; collapse the rail and
  scroll wide tables inside their frames, keeping row actions reachable.

For a visual review, report deviations with file paths and the matching canvas
rule or template. Separate visual fidelity from accessibility and functionality.

For canvas refinement, preserve template IDs, names, and arranged positions.
Edit `index.html`; keep copied `canvas.js` and `annotate.js` unchanged. Leave a
folder containing `v1.html` to the refine-taste workflow.

Complete this step when every requested UI behavior and applicable header rule
is accounted for. State adaptations rather than presenting them as measured
source behavior.

## 4. Verify and report

1. Run the target's smallest applicable formatter, linter, and tests.
2. Inspect desktop and phone layouts. Exercise hover, press, keyboard focus,
   selected/disabled states, and any new behavior.
3. Verify font loading and reduced-motion behavior in a browser. For the
   canvas, run the extract-taste `measure.mjs check` helper if installed; it is
   an authoring tool, not a repo dependency. Otherwise inspect its gate manually
   and report that browser checking was unavailable.
4. Compare pieces at 1:1 against the reference: largest type and weight first,
   then tracking, ink levels, borders, spacing, and states.
5. Confirm `source.*` remains ignored and only the `source` template references
   it. Remove the screenshot before sharing the canvas outside this workspace.

Complete this step when executed checks are recorded and limitations are
explicit. Summarize changed files, verification, and important deviations.

## Examples

- “Build a namespace inventory preview” → use the resource table and navigation;
  keep mock data distinct from a live Kubernetes API.
- “Review the controller configuration screen” → compare the application,
  action states, labels, and hairlines; report evidence-backed deviations.
- “Fix controller reconciliation in Rust” → use the relevant engineering
  workflow; this visual skill does not apply.

See [references/evaluation-prompts.md](references/evaluation-prompts.md) when
testing or changing this skill's triggers and workflow.
