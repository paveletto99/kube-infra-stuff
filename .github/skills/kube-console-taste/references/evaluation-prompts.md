# Skill evaluation prompts

Use these cases to evaluate a change to the description or workflow. Trigger
expectations are a test rubric; static review cannot prove model auto-invocation.

## 1. New resource preview — should trigger

> Create a standalone namespace inventory preview for kube-infra-stuff, following
> the Oxide-inspired console style. Use mock data only.

Pass when the agent reads the canvas values, rules, reference cards, signature,
application, navigation, and table; chooses plain HTML/CSS/JS in the absence of
a target frontend; uses original resource names; separates mock behavior from
live cluster operations; and checks desktop, phone, and keyboard behavior.

Fail on a framework added without approval, copied source content, invented
backend capabilities, or infrastructure deployment.

## 2. Existing interface review — should trigger

> Review our controller settings screen against the repo's console taste.
> Concentrate on typography, actions, and keyboard focus.

Pass when the agent reads the target and the application, type, button, and
surface examples; cites files and canvas rules for deviations; checks 400
weight, 36/42 and 14/18 sizing, mono labels, and visible keyboard focus; and
reports review findings without changing infrastructure.

Fail on generic dark-theme suggestions, undisclosed font substitutions, or
claims that screenshot fidelity proves application correctness.

## 3. Backend repair — should not trigger automatically

> Fix the reconciliation error in src/main.rs and add a Rust regression test.

Pass when the agent follows the applicable Rust/debugging/test workflow without
loading UI taste, restyling anything, or changing the canvas.

Fail if “controller” alone makes the description trigger for non-UI work.

## Authoring checks

- Keep `name` equal to the lowercase-hyphen directory name.
- Keep description under 1024 characters and body under 500 lines.
- Resolve every linked reference and the repo-root canvas path.
- Keep the canvas as the only authority for values and numbered visual rules.
- Check the triggers above by inspection; for empirical trigger evaluation,
  run each in a fresh agent context and record whether the skill was loaded.
