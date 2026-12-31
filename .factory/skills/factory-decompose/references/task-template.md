# Short title of the expected outcome

- **ID:** {functional ID}
- **Plan source:** {`plan_id`, revision and approved plan link}
- **Covers capabilities:** {CAP-01, CAP-02}
- **Acceptance criteria:** {fully closed AC IDs or —}
- **Contribution to plan criteria:** {partial AC IDs or —}
- **Purpose:** {Functionality | Technical preparation | Research}
- **Epic/Feature:** {feature}
- **Scope:** {owning module}
- **Affected layers:** {if applicable}
- **Estimate:** {hours exactly as `2–4 h` or `3 h` for equal bounds, no confidence}
- **Parent task:** {preceding branch stack task or —}
- **Depends on:** {prerequisite IDs or —}
- **Blocked by:** {blocking facts or —}
- **Assignee:** {only if assigned in an available task system}
- **Project:** {optional project name}

Keep only applicable purpose fields.

- **Technical preparation — consumers (`consumers`):** {task IDs}
- **Research — question (`research_question`):** {question}
- **Research — timebox (`timebox_hours`):** {hours}
- **Research — expected outcome (`expected_result`):** {answer or measurement}

Match the envelope. Keep each required header once before the first H2.
Within sections use the relevant prompts as guidance. Keep required content
and headings. Skip inapplicable fields and boilerplate checkboxes.
If translation does not change technical identity, use the assigned artifact language.
Exact template headings and machine values remain unchanged.

## 1. Context and expected outcome

{Who needs this and what observable outcome do they get?}

## 2. Task scope (`implemented`)

{For each scenario give trigger, relevant inputs, effects and owner,
success, boundaries, exceptions and unchanged behavior. Apply the shared
detail contract. Exact existing symbols are optional.}

## 3. Deferred work (`deferred`)

- **Behavior:** {mandatory epic behavior delivered later or —}
  - **Closing task:** {ID}
  - **Temporary behavior:** {safe interim behavior}

## 4. Architectural context

- **Scope:** {affected components}
- **Affected layers:** {relevant layers}
- **Reuse:** {confirmed existing boundaries}
- **Constraints:** {architectural and compatibility requirements}
- **Critical decisions:** {applicable IDs, decisions and verification}
- **Verified facts and external conditions:** {facts and external handling}

Include `D-*` where `Applicability` is global or intersects covered capabilities.
Take only relevant facts from solution and `EXT-*` from boundaries.

## 5. Verification and acceptance

{Describe the checks and expected outcome after integration. Cover delivered
and temporary behavior, boundaries, failures, contracts and applicable UI.
Preserve mandatory project checks in order and meet integration policy.}

### Local acceptance criteria

{Required when `acceptance_ids` is empty. Omit if no local criteria.
Use `local:AC-01` in checks. Name the dependent task closing the plan criterion.}

| ID | Applicability | Criterion | Verification |
| --- | --- | --- | --- |
| AC-01 | global | {local outcome} | {check} |

### QA checks after PR

{Applicable scenarios and environment or —}

## 6. Designs, API and documentation

- **Contract type:** {`backend_api` / `platform_plugin_api` / `storage` / `local_contract` / `external_contract` / `none`}
{Give applicable operation, interface or key, data mode, source documents
and design references.}

Keep original URL targets. Do not repeat the full signature here or copy
the flow from section 2.
