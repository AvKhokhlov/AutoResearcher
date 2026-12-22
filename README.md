# AutoResearcher
The repository goal is to make an agent which tracks experiments and help to verify hypothesis.

## Configuration inheritance

When creating an experiment, configuration is resolved with this precedence:

1. Inherited configuration from `parents` (including their profiles).
2. Explicitly selected `profiles` on the new experiment.
3. Explicit `overrides`.

Multiple parents are merged relative to their unique nearest common ancestor: identical or
one-sided changes merge automatically, competing changes require an explicit override, and
ambiguous ancestry falls back to conservative conflict detection. Lists are replaced atomically.
A selected model profile replaces the inherited model card rather than partially patching it;
overrides patch the resulting configuration. Inherited configuration is stored as canonical
JSON with a content hash, and parent experiments are never modified.

## Tests

Tests use an isolated local Neo4j instance and unique `test_*` projects; teardown only deletes the
test project nodes. Default connection settings are `bolt://localhost:7687` / `neo4j` /
`autoresearch`, overridable with `AUTORESEARCH_TEST_NEO4J_URI`,
`AUTORESEARCH_TEST_NEO4J_USER` and `AUTORESEARCH_TEST_NEO4J_PASSWORD`.

```bash
docker run -d --rm --name ar-test-neo4j -p 7687:7687 \
  -e NEO4J_AUTH=neo4j/autoresearch neo4j:5.17.0

python -m pytest -q
python -m pytest -m "not integration and not e2e" -q
python -m pytest -m integration -q
python -m pytest -m e2e -q
```

`tests/conftest.py` exposes the flat repository modules as the `autoresearch` package for tests and
registers the `integration`/`e2e` markers. E2E uses a deterministic stdlib fixture executable, not
real model inference.
