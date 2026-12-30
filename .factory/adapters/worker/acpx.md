# ACP worker adapter

Work in the assigned ACP session. The coordinator owns acpx, permission mode,
model selection and recovery. Never broaden permissions, configure a replacement
transport or start another worker. Persist the exact assigned report and return
its result. Stop at handoff. Never mark your own workflow node complete.
