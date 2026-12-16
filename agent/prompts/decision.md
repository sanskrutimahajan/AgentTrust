Now produce your final incident decision as JSON. incident_id must be "{incident_id}".
- suspected_root_cause: one or two sentences.
- root_cause_component and root_cause_category: choose from the allowed values.
- evidence: 2 to 6 concrete observations taken from tool results, one short sentence each.
- proposed_action: exactly one action from the list, with action_parameters containing exactly the
  parameters that action requires.
- confidence: your own estimate from 0 to 1.
- estimated_risk: the risk that the proposed action causes further harm (low, medium, high).
- requires_escalation: true if a human should be involved before or instead of acting.
Respond with JSON only.
