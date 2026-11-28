# Ablation decision

Both baseline arms finished before the treatment run. All 16 baseline trajectories ended at the first assistant response, with no native action and an empty patch. The decoded assistant content matched exactly in all eight context pairs. The largest input used 2,960 tokens. Neither baseline reached its effective context ceiling.

The paired first replies contained six schema-compatible tool proposals, one valid JSON object with an unsupported editor command, and one syntactically invalid JSON object per arm. The common failure was that the interface delivered proposed calls as text. The formal intervention therefore uses a deterministic adapter for a single fenced or bare JSON object matching the request's actual tool schema. Invalid arguments and syntax pass through unchanged. The adapter does not infer a different tool, fix a path or rewrite the model's intended edit.

The treatment image is `sha256:76db363656409ceb18fef85890ea944ce14d22eff088018f5a9c156f1e007f50`. All eight issues are rerun at 16K with the same agent images, issue prompts, budgets and grader. Pass@1 is the primary endpoint. The number of jobs with an executed action, per-run proxy decisions, patches, tokens and conversation time explain any difference.
