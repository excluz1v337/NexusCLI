# Security policy

NexusCLI is a local-first developer utility. The initial 0.1 release is
supported on a best-effort basis; it is not an audited security product.

## Reporting vulnerabilities

After the repository is published, use GitHub's private vulnerability reporting
feature if the maintainer has enabled it. Do not put secret material,
exploit payloads targeting third parties, private file contents or sensitive
logs in public issues. Include the affected version, a minimal reproduction
using your own local fixtures, impact and suggested mitigation.

## Safe operation

- Default retrieval and Git analysis use no AI network calls.
- Cloud AI requests require explicit opt-in and may include code or documents.
- API keys belong in the environment. The index is not encrypted by NexusCLI.
- Explicitly configured plugins and MCP servers run trusted code with local
  permissions; environment limits are not isolation or a sandbox.
- Git review is advisory. Treat repositories with untrusted Git configuration
  and executable content cautiously; do not rely on this tool to sandbox Git.
- Process termination and container restart require explicit confirmation.
- Keep Python and dependencies updated, and review provider privacy policies.

The [release review](docs/SECURITY-REVIEW.md) documents the tested boundaries and
residual risks.
