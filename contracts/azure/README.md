# Microsoft's published contracts, pinned

`specs/` holds verbatim copies of the API specifications the conformance suite
reads, so that it runs offline and gives the same answer each time.

| File | Source in Azure/azure-rest-api-specs |
| --- | --- |
| `azure-openai-2024-10-21.json` | `specification/cognitiveservices/data-plane/OpenAIInference/stable/2024-10-21/inference.json` |
| `openai-v1.json` | `specification/ai/data-plane/OpenAI.v1/azure-v1-v1-generated.json` |
| `foundry-project-v1.json` | `specification/ai-foundry/data-plane/Foundry/openapi3/v1/microsoft-foundry-openapi3.json` |
| `model-inference-2024-05-01-preview.json` | `specification/ai/data-plane/ModelInference/preview/2024-05-01-preview/openapi.json` |
| `content-safety-2024-09-01.json` | `specification/cognitiveservices/data-plane/ContentSafety/stable/2024-09-01/contentsafety.json` |
| `language-2026-05-01.json` | `specification/cognitiveservices/data-plane/LanguageAnalyzeText/stable/2026-05-01/analyzetext.json` |

- Repository: <https://github.com/Azure/azure-rest-api-specs>
- Commit: `699b1cecd72ba8c3fb61586603b1225b0abfcb20`, 25 December 2026
- Licence: MIT, Copyright (c) 2017 Microsoft, in [specs/LICENSE](specs/LICENSE)

[manifest.json](manifest.json) has the SHA-256 of each file, which the gate
checks, and the Microsoft Learn pages that give the rules the specifications
leave out. Those pages are linked and not copied.

| File here | What it is |
| --- | --- |
| [deviations.yml](deviations.yml) | Why each known deviation is there. Written by hand |
| [conformance.json](conformance.json) | The scorecard for machines. Generated |
| [CONFORMANCE.md](../../CONFORMANCE.md) | The scorecard for people. Generated |

## Move to a newer commit

1. Download each file from
   `https://raw.githubusercontent.com/Azure/azure-rest-api-specs/<commit>/<source>` over the copy here.
2. Put the commit and the new checksums in `manifest.json`, and the commit in this page.
3. Run `make conformance`. It lists what the new contract finds that nothing
   explains, and what is no longer so. Mend the simulator or `deviations.yml`
   until it writes the scorecard.
