# CoMSES.Net Agent Guide

## Agent Operating Principles

This file defines mandatory rules for coding agents working in this repository.

Decision priority:

1. Security, correctness, and data integrity
2. Maintainability and readability
3. Consistency with existing patterns

General approach:

- Make minimal, focused changes
- Do not refactor unrelated code
- Prefer extending existing patterns over introducing new abstractions
- Avoid duplicate logic; centralize reusable behavior
- If requirements are ambiguous, choose the simplest correct solution and state assumptions or ask for more input
- Do not introduce new dependencies or architectural patterns without clear justification

## Domain Invariants

This platform manages scientific software artifacts and publication metadata. The following are non-negotiable:

- Freeze submitted files while a release is published. File changes require a new version unless an operator unpublishes the release in the Django shell. Republishing freezes the current submitted files.
- Authorized descriptive metadata corrections may refresh generated files in the published package. Preserve the submitted file set and each file’s bytes.
- DOI assignment is version-specific and must not be changed retroactively
- Citation metadata must remain accurate and identify the same published version after corrections
- Metadata is consumed by external systems; preserve schema integrity and avoid lossy transforms
- Review and publication transitions must be explicit, auditable, and safe to retry without side effects (idempotent)
- File storage and database state must remain consistent; avoid partial updates
- Background tasks that affect publication or metadata must be safe to retry
- Permission checks must be enforced in the backend at object level
- Ensure consistent permission enforcement across views, APIs, and background tasks
- Default deny: do not expose restricted or unpublished content without explicit authorization

## Security and Engineering Baseline

- Validate and sanitize all external inputs at the serializer or form layer before reaching model or business logic
- Avoid raw SQL unless explicitly justified and reviewed
- Protect sensitive data; never expose secrets in code or responses
- Reuse existing permission and role-checking patterns
- When in doubt, choose the more secure implementation

## Backend Conventions (Django)

- Keep core domain logic in models; place cross-model workflows in dedicated modules
- Put reusable or nontrivial query logic in QuerySet methods and expose via model managers using `as_manager()`, for example:

  ```python
  class ProgrammingLanguageQuerySet(models.QuerySet):
      def pinned(self):
          return self.filter(is_pinned=True)


  class ProgrammingLanguage(models.Model):
      objects = ProgrammingLanguageQuerySet.as_manager()
  ```

- Compose QuerySet methods at call sites; avoid constructing complex ORM queries inline
- Do not bypass ORM, serializers, or permissions without explicit justification
- Generate migrations; do not hand-write migration files unless required and always review auto-generated migrations before committing
- The Huey task queue runs `immediate: False`, so the consumer process does not auto-reload on code changes. After changing task code in `tasks.py`, restart the affected service before verifying behavior — do not assume a code change to a task took effect.

## Frontend Conventions (Vue)

- Use Vue 3 Composition API with script setup
- Prefer Bootstrap utility classes before custom styling
- Keep API client logic in composables under `frontend/src/composables/api/`, for example:

  ```ts
  export function useContributorAPI() {
    const { state, get, searchUrl } = useAxios("/contributors/");
    async function search(params: UserSearchQueryParams) {
      params.page = params.page || 1;
      return get(searchUrl(params));
    }
    return { ...toRefs(state), search };
  }
  ```

- The Django REST API is not consistently transformed between snake_case and camelCase; `frontend/src/types.ts` has both conventions depending on whether a field is raw API response shape or a mapped view type. Check the existing type definition before assuming a field's casing.
- Be careful with date parsing assumptions from API responses

## Testing Expectations

- Run the relevant existing tests first. Add or extend a test when you can name a failure the suite would miss and explain why it matters. Prefer extending an existing test.
- Assert observable outcomes and invariants. For example, retrying publication must preserve the release's DOI. Derive expected results independently of the implementation. Use mocks at dependency boundaries and keep the behavior under test real. An assertion that merely repeats a mock's setup adds no coverage.
- For behavior changes, manually exercise the affected workflow end to end through its normal entry point. Try the expected path and relevant edge or failure cases. Verify the final outcome, including any changes to stored data or other side effects.
- Keep a small automated end-to-end suite to catch regressions in representative workflows. Add a case to that suite when it exercises a new common or critical path, or closes a specific coverage gap.
- Use repository-standard containerized commands for running tests and tooling
- Run targeted Django tests with `make test TEST_ARGS=<dotted.test.path>` and the full suite with `make test`.
- Let Django create, migrate, and tear down its own test databases. Test setup must leave the development database untouched.
- If `make test` fails in WSL with Docker daemon or credential-helper errors, prompt the user to start Docker Desktop for Windows and confirm before retrying

## Commit conventions

- Use Conventional Commit messages and keep commits logically scoped. Treat the diff as the record of what changed; commit bodies should capture why and any non-obvious decisions.
- Do not create commits unless the user explicitly asks.
- Use scopes only for established repository areas.
- For non-trivial changes, use concise lowercase `-` bullets for rationale, tradeoffs, or operationally relevant details that are not evident from the diff.
- Omit a body when it would only restate the subject or diff.
- Prefer branch-wide issue references in the pull request description. Do not repeat the same issue footer across every commit in a branch. Add a lowercase commit footer only when standalone traceability matters, such as for a direct fix, backport, or independently cherry-picked change.

## Environment and Commands

- Use Docker Compose workflow for local development
- Store agent runbooks, plans, checkpoints, and handoff artifacts in `docs/agents/`
- Keep reusable templates in `docs/agents/templates/`
- See `docs/agents/commands.md` for a minimal command index used by humans and agents
- Prefer repo-root-relative paths for links (for example, `docs/agents/commands.md`), not machine-absolute paths (for example, `/home/...`).
- Keep operational runbooks, backup and restore procedures, and full command catalogs in project docs
- Keep seed restoration, application configuration and validation in the shared [seed provisioning workflow](docs/agents/seed-provisioning.md); infrastructure owns cloud/storage/trust and activation remains a separate operator decision.
- Keep this file policy-focused; avoid long procedural walkthroughs
- `CLAUDE.md` should import this file (`@AGENTS.md`) rather than duplicate it, to avoid the two drifting apart
