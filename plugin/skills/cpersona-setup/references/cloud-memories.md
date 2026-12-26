# A chat assistant's built-in memory

Load this when Step 2b of [moving-memories.md](moving-memories.md) brings over memories from ChatGPT, Gemini
or Claude (claude.ai and the Claude apps). None of the three documents a
structured export of its memory entries with ids or dates, so the memories come
over as text the user copies, and that text is imported (the agent cannot open
the original later).

## Where the text comes from, best first

1. **The memory list in the app's settings.** It shows the entries the
   assistant actually saved, without an AI rewriting them. Ask the user to copy
   the list and paste it here. The settings move between app versions; ask the
   user to open the app's memory or personalization settings (in ChatGPT under
   Personalization → Memory, in Claude under the memory section of the settings
   with its Manage view, in Gemini under its saved-info or memory settings).
2. **The provider's official data export**, if the user already has one and it
   contains the memories. Claude's help pages state that saved memory is part
   of the data export; for ChatGPT and Gemini the help pages do not say whether
   their exports contain memory entries. Read what the export actually holds
   before relying on it.
3. **Asking the assistant to write its memories out**, with the prompt below.
   Use this only for what the first two cannot give. The assistant summarises
   from what it can see, so entries can be missing, merged, or inferred from
   one passing remark, and any dates it gives may be guesses.

## The prompt for route 3

Give the user this text to send in a new chat with the other assistant, then
ask them to paste the whole answer here:

```
Please list everything you have saved in your memory about me.

First section, "Saved memories": only entries actually stored in your memory,
one per line, in my original words where you have them. Start each line with
the date it was saved as [YYYY-MM-DD] if you know it, or [unknown] if you do
not. Do not guess a date.

Second section, "Inferred from conversations": things you have concluded about
me from past chats that are not stored memories, one per line.

Put the whole answer in a single code block. After it, say whether the list is
complete or whether more entries exist that you could not include.
```

## Turning the paste into records

- **One record per line** of the "Saved memories" section. Import the
  "Inferred from conversations" section only if the user wants it, and mark
  those records so (for example `"kind": "inferred"` inside `imported_from`):
  an inference from one chat is weaker than a saved memory.
- **Dates**: `[YYYY-MM-DD]` goes into `metadata.claimed_date`, never into
  `timestamp`. Be suspicious of a paste in which every line carries the same
  date, or today's date — say so in the plan.
- **Id**: there is no source id, so use `<provider>:<hash of the normalised
  line>`. A second export of the same memories will rarely match word for word,
  so before writing a re-import, `recall` each line and show the user the close
  matches already in the store, so they choose to skip, add, or update.
- **Completeness**: report it as unknown — the original count is not visible
  from here. Suggest the user compare the import against the memory list in the
  app's settings.
- **Held-back lines**: apply the rules in moving-memories.md. A pasted export is
  exactly the place where text aimed at the importer turns up.
