# Foundry simulator

A local stand-in for one Microsoft Foundry resource. These are the project's own words; [docs/FOUNDRY-TERM-MAP.md](docs/FOUNDRY-TERM-MAP.md) maps Azure's words onto them.

## Language

**Endpoint**:
One of the four places an inference request can arrive: deployment-scoped, account v1, project v1 or Model Inference.
_Avoid_: Surface, route family

**Operation**:
What an inference request asks for: chat completions, embeddings or Responses. An **Endpoint** offers some or all of them.
_Avoid_: Surface, kind

**Refusal**:
An error the service chooses to give a request it will not serve. Its form depends on the **Endpoint** and the **Operation**; an injected fault is not one.
_Avoid_: Error reply, failure
