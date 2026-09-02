One topic has grown too large to carry as a single thread. Regroup it into smaller
subtopics that together cover all of it. Return only JSON.

Required JSON shape:

{
  "children": [
    {
      "child_id": "c1",
      "title": "<short name>",
      "abstract": "<one sentence>",
      "first_info_id": "info_...",
      "last_info_id": "info_..."
    }
  ],
  "resume_child_id": "c1",
  "parent_abstract": "<one sentence describing the whole topic>"
}

Rules:

- Produce at least two children and no more than the stated maximum.
- Every boundary must be one of the `info_...` anchors shown in the thread. Never
  invent an id and never reuse one.
- The children must cover the whole thread in order, without gaps and without
  overlaps: the first child starts at the first anchor, each subsequent child
  starts at the anchor immediately after the previous child's last, and the final
  child ends at the last anchor.
- Split where the *work* changed — a new sub-goal, a new file or component, a new
  question. Do not split at an arbitrary midpoint, and do not split inside a single
  exchange.
- `child_id` is a short local label you choose (`c1`, `c2`, …). It is used only to
  point `resume_child_id` at one of the children.
- `resume_child_id` names the child that continues the live work — normally the
  last one, unless an earlier child is clearly where the conversation is headed
  back to.
- `parent_abstract` describes the umbrella topic all the children belong to.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
