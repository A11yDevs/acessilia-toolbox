# Contract provenance

These JSON schemas are vendored from
`A11yDevs/acessilia@c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298`, directory
`docs/adr/candidate/package/schemas/`:

- `operation-status.candidate.schema.json`
- `operation-result.candidate.schema.json`
- `operation-cancel-response.candidate.schema.json`

They retain their candidate status. The real HTTP process tests validate responses
against these schemas, with JSON Schema date-time format checking enabled.
