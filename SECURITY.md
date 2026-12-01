# Security

Do not put credentials, personal match exports, recordings, production URLs, or acquired third-party corpora in Git. Use environment variables or an operator-controlled secret store. Shipped credential-looking strings are documented placeholders or synthetic test inputs.

The local demo is intended for loopback access. Before deploying, review authentication, TLS, network exposure, database access controls, dependency updates, host permissions, log redaction and retention. Keep collection and deployment examples outside `.github/workflows` until explicitly configured for your own infrastructure.

To report a suspected vulnerability, use GitHub private vulnerability reporting if enabled. Otherwise contact the repository owner privately; do not post credentials, exploit details involving a live deployment, or personal data in a public issue. If a credential leaks, revoke or rotate it before attempting repository cleanup.
