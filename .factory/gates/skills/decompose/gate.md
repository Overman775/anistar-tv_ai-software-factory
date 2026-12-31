# Decompose gate

`cli decompose run validate --run RUN --request KEY` checks delivered bytes against the registered manifest, approved source, CAP and AC coverage, task metadata, dependencies, estimates and cycles. The selected project checks run on that candidate. Record their actual output under the checked basis. A newly repaired candidate requires fresh checks and an independent verdict on its exact bytes.

Only fresh checks and an accepted [review](review-contract.md) permit
[local assembly](../../../skills/factory-decompose/references/output-contract.md).
Implementation and external publication each need user authority.
`cli decompose graph` diagnoses inputs only.
