# MCP Tools Contract

All tools are exposed via `FastMCP` over Streamable HTTP / SSE.
**Strict Schema Rule:** Every parameter MUST be a flat primitive (`str`, `int`, `bool`, `Literal`) so `llama.cpp` grammar conversion succeeds in `smlq_sfw`.

## 1. `search_vault`
* **Description:** `Hybrid semantic and keyword search across Obsidian notes.`
* **Parameters:**
  * `query: str` — Natural language search query.
  * `tag: str = ""` — Optional single tag filter without `#` (empty = no filter).
  * `folder: str = ""` — Optional folder prefix filter (e.g. `"Projects/"`).
  * `limit: int = 5` — Max results to return (clamped to `1..10`).
* **Behavior:** Embeds `"search_query: " + query`, runs RRF hybrid search, returns formatted snippets with file paths, heading breadcrumbs, and outgoing `[[wikilinks]]`.

## 2. `read_note`
* **Description:** `Read full note content or a specific markdown section by heading.`
* **Parameters:**
  * `path: str` — Relative path inside vault (e.g. `"Daily/2026-12-11.md"`).
  * `heading: str = ""` — Optional exact heading text without `#` (empty = read whole file).
* **Behavior:** Validates path jail. If `heading` is provided, extracts only that heading and its subsections until the next heading of equal or higher level. Truncates output to 12,000 chars with a `[TRUNCATED]` marker if oversized.

## 3. `create_note`
* **Description:** `Create a new markdown note with optional YAML frontmatter tags.`
* **Parameters:**
  * `path: str` — Relative path ending in `.md`.
  * `content: str` — Markdown body.
  * `tags_csv: str = ""` — Comma-separated tags (e.g. `"idea, python, mcp"`).
* **Behavior:** Fails if file already exists (prevents accidental overwrite; agent must use `update_section` or `append_to_note`). Creates parent directories if needed, writes YAML frontmatter (`created`, `tags`), writes atomically, commits to Git.

## 4. `append_to_note`
* **Description:** `Append text to the end of a note or under a specific heading.`
* **Parameters:**
  * `path: str` — Relative path to an existing `.md` file.
  * `content: str` — Markdown text to append.
  * `heading: str = ""` — Optional target heading; if empty, appends to EOF.
* **Behavior:** Acquires per-file lock, inserts `content` cleanly before the next sibling/parent heading (or at EOF), commits to Git.

## 5. `update_section` (Destructive — Confirmation Required in Bot)
* **Description:** `Replace the body of a specific heading section in an existing note.`
* **Parameters:**
  * `path: str` — Relative path to an existing `.md` file.
  * `heading: str` — Target heading text (without `#`).
  * `new_content: str` — Replacement body for that section.
* **Behavior:** Fails if `heading` is not found or is ambiguous (matches multiple headings at the same level). Replaces only the body belonging to that heading, preserves frontmatter and other sections, commits to Git.

## 6. `delete_note` (Destructive — Confirmation Required in Bot)
* **Description:** `Move a note to the vault .trash folder.`
* **Parameters:**
  * `path: str` — Relative path to an existing `.md` file.
* **Behavior:** Moves file to `.trash/<timestamp>_<filename>.md`, removes its rows from PostgreSQL, commits deletion to Git.
