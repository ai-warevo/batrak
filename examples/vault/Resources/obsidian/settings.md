---
tags: [resource/obsidian, type/notes]
created_at: 06.12.2026 09:10:00
updated_at: 06.12.2026 09:10:00
---

# Obsidian Settings

Notes link with relative Markdown paths; the wikilink syntax is switched off in the app settings.

## Link format

A relative link resolves against the folder of the note that contains it, so `[MCP](../mcp.md)` inside `Areas/it/README.md` points at `Areas/mcp.md`. Spaces travel percent-encoded: `[Home Office](Home%20Office.md)`.

## What the parser ignores

- A digit-first hash such as #2024 is not a tag.
- An inline code span such as `#secret` is not a tag either.
- External URLs such as https://example.com/#frag are never note links.
- A fenced block is opaque:

```text
# not a heading
[fake](Nowhere.md)
```
