---
name: freecad-mcp
description: "Design, inspect, edit, validate, simulate, and export FreeCAD models through the embedded FreeCAD MCP server. Use for parametric parts, CSG, sketches, PartDesign, assemblies, STEP/STL import, mesh repair, FEM, enclosures, manufacturing fit, and 3D-printable output. Also use for FDM/FFF design rules: nozzle-scaled walls, overhangs, bridges, horizontal holes, print orientation, per-side fit clearance, and PLA/PETG/ASA material choice. Also use to measure, repair, change, or export an existing FCStd model."
---

# FreeCAD MCP

Drive FreeCAD through the structured MCP tools. Use native CAD knowledge to choose the model strategy. Use this skill for tool order, server-specific payloads, and validation.

## Load only the required references

Follow this graph. Read each selected file directly from this page.

```text
START
├─ Need exact tool arguments or failure rules? → references/mcp-tools.md
├─ Need parameters, expressions, or spreadsheet cells? → references/fundamentals.md
├─ Need connection, auth, tasks, consent, or limits? → references/protocol-security.md
├─ Need a common call sequence or payload? → references/recipes.md
├─ Need to choose the model representation? → references/modeling.md
│  ├─ Sketch profile or constraints? → references/sketcher.md
│  ├─ Scripted Part or booleans? → references/part-topsolids.md
│  └─ Placement, attachment, or links? → references/placement-attachment.md
├─ Need document, property, unit, or identity rules? → references/fundamentals.md
├─ Need fit, bounds, topology, or final proof? → references/validation.md
├─ Need STL, STEP, 3MF, mesh import, or repair?
│  ├─ Standard export, mesh details, or repair? → references/export-print.md
│  └─ Python escape hatch? → references/python-export.md
├─ Need an FDM/FFF-printable design, print orientation, fit, or filament choice? → references/printability.md
│  └─ Exact overhang, bed-chamfer, teardrop, wall, or build-volume payload? → references/recipes.md
├─ Need an electronic component or enclosure? → references/electronic-components.md
├─ Need FEM? → references/fem.md
├─ Did a call fail or time out? → references/troubleshooting.md
└─ Need external issue, release, or community evidence? → references/community-support.md
```

Read `references/mcp-tools.md` only when the active tool schema or a server edge case matters. Read `references/recipes.md` before composing a common multi-call workflow.

## Execute this loop

If `request_agent_session` is the only available tool, follow [session enrollment](references/protocol-security.md#session-enrollment) before starting the model workflow.

1. Call `discover_capabilities`.
2. If `gui.state` is busy, wait before dependent GUI calls.
3. If `gui.state` is stuck, stop GUI calls.
4. Use `inspect_documents` to find the requested open model. Reuse its internal `name` across turns. Call `open_document` for a file that needs loading and `reload_document` when you need to refresh the model from disk.
5. Call `inspect_objects` before you edit an existing model.
6. Resolve only missing inputs that change geometry or authorization.
7. Choose the smallest correct model strategy.
8. Build one dependency stage.
9. Inspect returned names, states, bounds, and solid counts.
10. Re-read each changed property, cell, link, or file effect.
11. Validate the stage before you add dependent features.
12. Save the editable source before expensive or destructive work.
13. Validate geometry, fit, and placement with text evidence; review visual form with `capture_view` only at the points in [Spend images on form](#spend-images-on-form).
14. Export only the intended final objects.
15. Report tool results as evidence, not as inferred success.

If discovery returns a `sessionId`, keep document names, paths, and grants with that ID. Recheck the session and inventory after reconnecting or changing endpoints. Use only internal `name` fields from that inventory for object and document references. Display labels are for presentation. Use millimetres unless the live property or source specifies another unit.

## Choose the model strategy

Use existing FreeCAD and CAD knowledge first. Do not discover standard CAD operations by trial and error.

| Goal | Preferred strategy | Use instead when |
|---|---|---|
| One editable mechanical component | `PartDesign::Body` plus `create_feature` | Use scripted Part for compact deterministic CSG without feature-history requirements. |
| Simple primitive or supported object | `create_object` | Use `create_feature(kind="primitive")` when it must live inside a Body. |
| Several independent objects | `create_objects` | Use sequential calls when one object depends on a returned name. |
| Constrained feature profile | `create_feature(kind="sketch")`, then `edit_sketch` | Use scripted geometry only for unsupported sketch operations. |
| Native PartDesign feature | `create_feature` or `edit_feature` | Use `edit_object` only when the typed feature API does not cover the property. |
| Existing native property change | `edit_object` or `edit_objects` | Use `edit_parameters` for dynamic properties and expressions. |
| Independent scalar parameters | Supported `App::VarSet` plus `edit_parameters` | Use `Spreadsheet::Sheet` when formulas, aliases, or a parameter table matter. |
| Stable exact CSG | `create_object` with `Part::Cut` (`Base`/`Tool` links) or `Part::MultiFuse` (`Shapes`), gated by `expected_solids`/`expected_bounds`, then `validate_geometry` | Use `run_script` only for other Part shape operations; query targets are refused in `Base`/`Tool`. |
| Imported STEP or STL | `import_model` | Use `run_script` only for unsupported formats or mesh repair. |
| Fit or interference decision | `measure` plus `validate_geometry` | Use `inspect_topology` first when a specific face or edge matters. |
| Manufacturing output | `export` | Do not use ad hoc writer code for STL, STEP, 3MF, or FCStd. |

Prefer origin planes, datum geometry, named parameters, and master sketches. Avoid generated face and edge references when an upstream edit can change topology.

## Use the tools in canonical order

Use the phases below as the default call order. Use `tools/list` for the live enabled tool surface and schemas.

1. **Discover:** `discover_capabilities`.
2. **Resolve documents:** `inspect_documents`, `new_document`, `open_document`, `import_model`, `save_document`, `close_document`, `reload_document`. When the user asks to replace individual file approvals with a project grant, call `request_project_folder` with the project's absolute path and a short reason.
3. **Resolve objects:** `inspect_objects`, `inspect_user_context`.
4. **Mutate objects:** `create_object`, `create_objects`, `edit_object`, `edit_objects`, `delete_object`.
5. **Prove geometry:** `validate_geometry`, `measure`, `inspect_topology`.
6. **Control parameters:** `edit_parameters`.
7. **Control sketches:** `inspect_sketch`, `edit_sketch`.
8. **Control PartDesign:** `create_feature`, `edit_feature`.
9. **Deliver or analyze:** `export`, `capture_view`, `run_fem`.
10. **Escape only when required:** `run_script`.

This list covers every registered tool. Read [the exact tool matrix](references/mcp-tools.md#tool-matrix) before the first unfamiliar group call.

The protocol also provides `server/discover`, `tools/list`, `tasks/get`, `tasks/update`, `tasks/cancel`, `resources/list`, `resources/read`, and `subscriptions/listen`. Use `tools/list` for the live schemas. Poll detached `measure`, `export`, `run_fem`, or `run_script` calls with `tasks/get` until terminal. Treat cancellation as cooperative.

## Apply tool-use rules

- Use structured tools before `run_script`.
- Use `run_script` only for a named unsupported operation.
- Keep each script short, deterministic, and idempotent when possible.
- Never send unverified native `Sketcher.Constraint` constructor forms.
- Use `create_objects` only for independent entries.
- Read `nameMapping` before you create links between batch-created objects.
- Use `edit_objects` for one atomic multi-object change.
- Write spreadsheet cells only through `properties.cells` with address or alias keys.
- Require `cellContentsPersisted: true` after a spreadsheet write.
- Pass `expected_generation` on object, sketch, or feature edits after an earlier inspection.
- Pass `expected_solids` and `expected_bounds` when the design determines them.
- Pass `expected_volume` (mm³ `min`/`max`) and `expected_topology_counts` (query count ranges) on writes when the design fixes them. A miss rolls the write back; a pass returns `expectationResults`. They prove counts, not intent: a symmetric wrong-face cut can keep both.
- Read bounds as feature results: a PartDesign pad or pocket reports the cumulative Body result, not only the material it added or removed. Establish orientation from geometry and explicit axes, never from object labels. Verify wall thickness with `measure` (faces or section) or `inspect_topology` before attributing a parameter value to a specific wall. After locating the relevant objects in an existing model, narrow further reads to those objects with `objects` plus `detail: "full"` and `property_filter`.
- Address topology with the shared targets: whole object `{"object":"Name"}`, signed reference `{"object":"Name","subelement":"<token>"}` taken from `inspect_topology` or `inspect_user_context` rows, or declarative query `{"object":"Name","query":[{"role":"face","selector":">Z"}]}`.
- Reuse one query descriptor across `measure` targets, `create_feature` subelement lists, link properties such as FEM `References`, and `capture_view` focus. A consumer that needs exactly one shape refuses `selection_empty` or `selection_ambiguous`; a set consumer expands the matches and reports `resolvedSelections` receipts carrying the selection-time generation.
- Selectors use the bounded CadQuery grammar. Named views keep CadQuery meanings, not FreeCAD camera names: front=>Z, back=<Z, left=<X, right=>X, top=>Y, bottom=<Y. Never send a raw `FaceN`/`EdgeN` label as durable input; sign it through `inspect_topology` first.
- Omit `response_detail` and `detail` for compact results; pass `"full"` explicitly when before/after deltas matter.
- `edit_feature` edits nine kinds: `pad`, `pocket`, `hole`, `gear_profile`, `fillet`, `chamfer`, `linear_pattern`, `polar_pattern`, `revolve`.
- Use document-space bounds: `[xmin,ymin,zmin,xmax,ymax,zmax]`.
- Use plain numbers for mapped quantity properties.
- Use quantity strings only where the schema requires strings, such as sketch datums or FEM material maps.
- Treat `close_document` as discard, never save.
- Re-read persistence-sensitive changes after recompute or save.
- Do not delete objects with unresolved dependents.
- Do not issue more GUI calls after `GUI_DISPATCH_STUCK`.
- Before you interpret "this", "these", selected entities, or a screen-relative reference, call `inspect_user_context` and read its reported selection and view. Pass its returned targets explicitly into the next tool; a selection report is not authorization.
- Request the context image (`include_image: true`) when you must interpret what the user currently sees. `capture_view` reframes the scene, so it does not show the user's viewport. `inspect_user_context` reports state at call time, not at message time; re-inspect after a relevant generation change or when the user asks you to change the selection.
- Read `inspect_user_context` `unavailable` markers as missing evidence, not negative answers; a null without a marker is genuine empty state. Entries cap at 64 rows; read `count` and `truncated` before you assume the whole selection is reported.
- Native `FaceN`/`EdgeN` names in a context report are diagnostics, not durable targets. When the observation stays ambiguous, ask one specific clarification question instead of guessing.

## Spend images on form

Text evidence gives dimensional proof. A `capture_view` image gives only qualitative evidence of form. In one FreeCAD 1.1.3 profile, text tool calls took 29–38 ms and returned a few hundred tokens. A `detail` capture took 0.24 s. An `overview` capture renders seven views. It took 1.40 s and cost about 1,800 image tokens at its default size. Costs vary by client and model.

- Answer dimension, position, orientation, count, and fit questions with `validate_geometry`, `measure`, or `inspect_topology` first.
- Pass `include_material_change: true` on an edit when the location of the added or removed material matters. `materialChanges` reports the volume and bounds of each, as text.
- Read a profile with `measure(mode="section")`. It returns exact lines and circles in document coordinates.
- Do not capture an image after each stage.
- Capture once after you locate the relevant objects in an unfamiliar model, and once before delivery.
- Capture also when text evidence conflicts, or when the user asks for a visual review.
- Capture also for a form question that text cannot state: overall shape, a missing feature, or an accidental rotation.
- Use `detail` with a `focus` for one feature. Use `overview` only when the orientation or form of the whole model is in question.
- Pass a smaller `width` and `height` when coarse form is enough. In the profile, a smaller size cut image tokens but not overview render time.
- Do not repeat a capture with the same mode, focus, and settings while the geometry is unchanged.

## Build with checkpoints

Build in this dependency order:

1. Create the document and base form.
2. Create stable references and profiles.
3. Add additive features.
4. Add subtractive features.
5. Add patterns and transforms.
6. Add thickness, fillets, and chamfers late.
7. Set final placement and visibility.
8. Validate and save the stage.

Use one transaction-sized tool call per coherent stage. Do not place the whole design in one long script. Save the last valid FCStd state before high-cost features.

Prefer sketch arcs for stable corner radii. Generated-edge fillets and chamfers can break after topology-changing upstream edits.

## Validate before delivery

Require all applicable evidence:

- The final object has no `Invalid`, `Error`, or `Touched` state.
- `validate_geometry` reports a valid shape.
- The solid count matches the design.
- The volume is positive when a solid is required.
- The bounds match the design within a stated tolerance.
- `measure(mode="difference")` reports the added or removed material when a change must be quantified (`difference_volume` is the material of `a` that `b` does not cover; an empty result reports `difference_volume` 0 with null bounds).
- `measure(mode="distance")` confirms clearance magnitude and `measure(mode="interference")` confirms no volumetric overlap, or record both decisions in one `validate_geometry` call with `checks`: `clearance_min` passes only when distance >= min AND the common volume is zero; `interference_max` passes when the common volume <= max.
- The visual review follows [Spend images on form](#spend-images-on-form).
- The export readback matches the source bounds and solid intent.

A positive distance alone does not prove separation. A zero common volume does not prove clearance; it is contact evidence only. Use both measure modes, or `validate_geometry` with `clearance_min` plus `interference_max`, for mating parts.

For FDM/FFF output, read `references/printability.md` before final geometry. Choose the build orientation before overhang-sensitive features, then apply its extrusion-scale, overhang, material, and per-side fit rules. Mark unsourced fit values and uncalibrated clearances as assumptions.

## Handle failures

Read `details.reason` first. If `details.nextTool` exists, call that tool. Never call a `details.nextAction` value as a tool.

After an uncertain timeout, inspect state before retrying. A timed-out GUI operation can still complete and duplicate a repeated mutation. After `GUI_DISPATCH_STUCK`, call only GUI-independent `discover_capabilities` until health returns.

`run_script` is opt-in arbitrary Python with the FreeCAD user’s privileges. Never place credentials or untrusted code in it. Never print the bearer token.

## Finish with a compact report

Report:

- The document and final internal object names.
- The chosen representation and important named parameters.
- The validation result, solid count, volume, and bounds.
- The fit measurements and tolerance when applicable.
- The saved FCStd path and export readback.
- The print orientation and assumptions when applicable.
- Any unverified behavior or blocked operation.
