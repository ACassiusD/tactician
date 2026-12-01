# Architecture

`tactician.db` provides one connection abstraction for SQLite and Postgres. Documents retain canonical source content and metadata. Evidence units retain searchable spans, parent relationships and timestamps. Derived coaching examples reference validated spans; reasoning clusters retain their member identities and patch constraints.

`tactician.search` performs full-text retrieval. `tactician.bundle` assembles bounded evidence groups and explicit source coverage. `tactician.api` exposes bearer-authenticated REST operations. `tactician.mcp_server` exposes evidence and personal-timeline tools over a local MCP service.

Personal game ingestion is separate from public research collection. Raw events, normalized observations, and match metadata retain provenance. Timeline responses redact sensitive payload fields and apply query bounds. Real game files are not included in this edition.

SQLite supports local development with FTS5. Postgres supports durable deployments with native full-text indexing. Relevance ordering can differ between backends. A successful local test suite does not establish live source availability or production throughput.

The reference deployment binds API and MCP ports to loopback. Public access, authentication, secret storage, and host permissions require an operator's review. The example production helper is not installed or executed by this repository's test CI.
