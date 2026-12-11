# Backend AI workflows after ADA-30

See [SPEC-02](SPEC-02-ai-triage-and-review.md) for the current status and the
[historical July rollout diagram](diagram-ai-workflows.svg) for the original design.

```mermaid
flowchart TD
    subgraph Unchanged["Unchanged by ADA-30"]
        E1["Issue opened or manual dispatch"] --> W1["Gemini Issue Triage<br/>gemini-triage.yml"]
        E2["Authorized @gemini-cli comment / approval"] --> W2["Gemini Invoke<br/>gemini-invoke.yml"]
    end
    subgraph Retired["Disabled and removed by ADA-30 — no event paths"]
        R1["Claude Review (independent model)"]
        R2["Gemini Review"]
        R3["Gemini Scheduled Issue Triage"]
    end
```
