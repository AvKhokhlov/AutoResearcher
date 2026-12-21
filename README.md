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
