# Answering from memory: reconstruct

> **Applies to: CPersona {{ version_line }}.**

`reconstruct` is the way an agent answers a question from memory. `recall`
returns rows ranked against the query; `reconstruct` runs the same candidate
search and returns **items**: units of memory, each quoting verbatim the parts of
its most relevant record that matched the query. No model is called and nothing
is summarised, so every sentence an item carries was written by whoever stored
it.

## What comes back

Each item quotes one record, its head, in `content`, and `head_ref` names that
record. When other records support, correct or contradict it, the item lists
them in `claims`, newest first, each with its `ref`, `as_of` (when it was
stored) and `why` it joined the item; `excerpts` quote them. `roles` says what a
referenced record is to a claim: `supports`, `supersedes`, `corrects`,
`qualifies`, `contradicts` or `temporal_predecessor`. `conflicts` appears only
when two records cannot be ordered.

A response adds fields only when the server did something other than asked:
`count_policy` and `budget_policy` when a value was clamped or forced, `bounds`
when a limit cut evidence, `gate_fallback` when the quality gate let nothing
through and weaker matches were returned. Their absence does not say that the
items suffice or that the whole store was searched.

## Count, depth and budget

Three arguments bound a response, and each answers a different question.

| Argument | Bounds | Default |
| --- | --- | --- |
| `count` | How many items come back. A ceiling, not a target: fewer is a normal result and carries `shortfall_reason`, and nothing is padded. | 10 |
| `top_k` | How many candidate rows the search hands to bundling, at most 100. Raise it when items are missing evidence; raising `count` does not help. | set by the server |
| `budget` | How many characters of quoted text (`content` plus `excerpts`) the response may carry. Excerpts are dropped before any item is, so a small budget shortens items and never removes one. | set by the server |

A few reserved items (`reserved_count`) may follow the window: records that the
[block arm](#long-records), a [time cue](architecture.md#reaching-past-the-scan-window)
or the far seats held a place for.

Records of one source stored within `CPERSONA_RECONSTRUCT_ADJACENCY_SECONDS` of each
other (60 by default) come back as one item, since they are usually one conversation.
`adjacency_seconds` sets that window for a single call, from `0` to `86400`. With `0`
time joins nothing, which suits records that were imported together and were stored
seconds apart without belonging together.

## Modes

`mode` names an answer size. `lite` and `pro` keep the returned JSON under a cap
in cl100k_base tokens, with a notice for the user, such as an update notice, set
aside from the cap.

| Mode | Cap | For |
| --- | --- | --- |
| `lite` (the default) | 3,000 tokens, quoting up to 2,800 characters unless `budget` is given | a question one or two records answer |
| `pro` | 5,000 tokens, 15 items by default, quoting as much as the cap holds | a question that needs several records |
| `full` | none | the whole response: it keeps the `ranges`, `bounds` and budget fields the other two leave out, and follows declared relations (`max_hops`) |

`lite: true` is the older spelling of `mode: "lite"`, and `lite: false` of
`mode: "full"`.

## Reading further

An item quotes the parts of its record that matched. To read more, call
`get_contents`, smallest step first:

1. the item's `expand`, passed as it is;
2. the neighbours of a quote's node or block, for example
   `{"ref": "mem:<id>", "node": [i - 1, i + 1]}`;
3. the bare `head_ref`, which returns the whole record.

`get_contents` takes up to 20 refs per call and returns up to 40,000 characters.
It never cuts a record to fit: refs past the budget come back in `deferred`, to
be asked for again. A range that cannot be served exactly comes back in
`unresolved` with its reason, rather than widened to the whole record, and a
`revision` from an `expand` refuses to serve a record rewritten since.

## Long records

A memory holds up to 16,000 characters (`CPERSONA_MAX_CONTENT_LENGTH`). Two
structures let recall and `reconstruct` work inside a long one.

- **Nodes.** A record longer than the embedding model can read at once is
  divided into contiguous spans with no gap and no overlap, each embedded on its
  own. They are built by the background task queue after `store` returns, so a
  new long record gets them shortly afterwards; `check_health`'s `missing_nodes`
  check reports a record without them, and its repair builds them, 50 records a
  run.
- **Blocks.** Every record is also divided into clause-sized blocks, at most 512
  per record, by a deterministic rule that calls no model. Each block keeps a
  one-bit code for a fast first pass and a one-byte-per-dimension vector to
  re-rank the best 200. The block arm uses them to reach a record whose
  whole-text vector does not bring it back, such as one whose answer sits in its
  last paragraph, and holds two places in the result for such records. It is on
  by default, and `CPERSONA_BLOCK_RETRIEVAL_ENABLED=false` turns it off. From 2.6.7 it reads the
  blocks from an [index file](index-files.md#the-block-index-file) beside the
  database when one is there.

`reconstruct` quotes passages: blocks extended to the range of text that governs
them, ordered across all items by how strongly they answer the query. A record
up to `CPERSONA_RECONSTRUCT_QUOTE_CHARS` (800 characters by default) is quoted
whole instead. Under `lite`, the first item's record is always quoted whole, and
other short records compete with the passages of longer ones for the budget.

## Recall's preview

`recall` itself returns the first 500 characters of a long row
(`CPERSONA_RECALL_PREVIEW_CHARS`), and an `excerpt` of up to 800 characters with
the part that matched the query (`CPERSONA_RECALL_EXCERPT_CHARS`). Each row's
`ref` reads the rest through `get_contents`, and `full_content=true` returns
whole rows within a 200,000-character budget per response.

## Design records

These pages record how the behaviour above was decided, with the measurements
behind it. They are point-in-time records; where one disagrees with this page,
this page is current.

- [Reliable Recall (2.6), section 7](RELIABLE_RECALL_2_6.md#7-reconstructive-recall-the-exit): the contract of `reconstruct`
- [Evidence allocation](EVIDENCE_ALLOCATION_DESIGN.md): how passages are ordered across items and cut by the budget
- [Overflow tree](OVERFLOW_TREE_DESIGN.md): nodes
- [Block reach](BLOCK_REACH_DESIGN.md) and the [block candidate contract](BLOCK_CANDIDATES_CONTRACT.md): blocks, the block arm and its index file
- [Recall preview tier](RECALL_PREVIEW_TIER_DESIGN.md): previews, excerpts and `get_contents`
