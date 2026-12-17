# Source and scope

- Reference: <https://oxide-console-preview.vercel.app/projects>.
- Captured: 2026-12-17; desktop 1440 × 900, phone 390 × 844 CSS px.
- Output: `taste/oxide-console/index.html`, relative to the repo root.
- Method: Chromium-rendered screenshots, computed styles, and public stylesheet
  declarations using extract-taste's measurement helper.
- Scope: the Projects page in its rendered dark mode. Light-theme declarations
  exist in the stylesheet, but were not observed and are not a second taste.
- The page is an interface, with SVG icons and no photos, video, or canvas scene.
  Its signature is an emerald resource heading surrounded by spare dark ground.

## Evidence and adaptations

Exact measurements come from rendered CSS: OKLCH colors, typography, borders,
radii, control and row heights, padding, and transitions. Layout shares are
screenshot-derived; the desktop rail is 228px at 1440px, about 16%. The content
gutter is 40px desktop and 24px phone. The phone capture hides the rail, retains
the 36px heading, and puts wide table content behind a clipped/scrollable frame
with the action column at the right.

The palette's ≈89% ground / ≈5% notice / ≈3% panel split is an approximate
grouping from screenshot pixels, not a semantic requirement for every screen.
Tiny ink and accent shares are estimates; hover colors are CSS evidence rather
than pixel shares from the resting screenshot.

The capture samples hover on the selected navigation link, primary action,
notice link, and context link. Their sampled screenshots appear unchanged.
The stylesheet explicitly defines the primary hover fill as
`oklch(30.8% .0938 180.4)`. The canvas uses that declaration, rather than
claiming the screenshot shows it. Global focus is a 2px outline in
`oklch(56.3% .1714 170.4)` with a 100ms outline-width transition.
Press has no measured scale or translation; the canvas leaves it stationary.
Primary disabled ink is a 40% OKLab mix with transparency from source CSS.
It was not displayed as disabled in the initial page.

Only interaction transitions were active. The stylesheet contains unused
spinners, loading bars, and other keyframes; these are not evidence for adding
looping motion to this taste.

The settings form is an original application of the taste. Its inputs, copy,
validation, and local-save behavior are adaptations, not captured features of
the Projects page. Its fields must not be treated as an existing controller
configuration API.

## Fonts and ownership

The source loads SuisseIntl 400 and GT America Mono 400. Its stylesheet also
declares other weights, but this page uses regular text only.

- SuisseIntl → Inter 400: open-license sans substitute, SIL Open Font License.
- GT America Mono → IBM Plex Mono 400: open-license mono substitute, SIL OFL.
- Keep measured font sizes, line heights, and tracking; substitutions still
  change glyph widths and appearance. The canvas is not pixel-identical type.
- Google Fonts loads these substitutes once in the canvas head. Network access
  is needed for those faces; offline viewing uses Helvetica/Arial and monospace.
  A production interface should use its established licensed-font delivery.

The only copied image is `source.png`, the whole first desktop screen. Its
neighboring `.gitignore` excludes `source.*`; clones will not include it.
The Source piece handles an absent reference with its URL and explanatory text.
If restoring it, capture the URL again and keep it ignored.

Every other piece uses original words, SVG geometry, and CSS. Keep the source's
brand, user names, resource names, icon paths, proprietary font files, and
illustrations out of shipped interfaces.

## Repo fit

The root Cargo package is `k8s-custom-controller`; Rust source lives in `src/`.
The workspace contains Kubernetes, Terraform, kind, and observability examples,
plus `agents-substrate/`. These are domain context, not authorization to operate
on a cluster or to add a frontend framework.

Keep this skill and its taste assets repo-local. The canonical skill lives in
`.github/skills/kube-console-taste/`; `.claude/skills` links to `.github/skills`
for Claude Code and OpenCode compatibility. Supporting references use paths
relative to the skill folder. Find the canvas by its explicit repo-root path
so discovery through a symlink does not change how it resolves.

`.opencode/skills/kube-console-taste/SKILL.md` is a native OpenCode discovery
pointer to the canonical skill, for environments that do not follow the
compatibility symlink. If the current session has not discovered a newly added
skill directory, use `/reload` and then `@kube-console-taste`.
