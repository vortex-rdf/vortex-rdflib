# SPARQL pushdown

`vortex-rdflib` runs SPARQL queries with rdflib's engine. In addition, a
[`VortexRdflibStore`](../src/vortex_rdflib/store.py#L47) installs a hook that
answers the parts of a query it supports itself. The hook works on the store's
integer term codes instead of rdflib terms. Everything it does not support is
left to rdflib.

This document explains how the hook works, what it does for each SPARQL
feature, and where in the code each step happens.

## Source code

| File | Role |
| --- | --- |
| [`pushdown/`](../src/vortex_rdflib/pushdown/__init__.py) | The hook and the planner, one module per concern: |
| &nbsp;&nbsp;[`hook.py`](../src/vortex_rdflib/pushdown/hook.py) | registering the hook, the query's scope, and dispatching each algebra node to its handler; |
| &nbsp;&nbsp;[`head.py`](../src/vortex_rdflib/pushdown/head.py) | `Project`, `DISTINCT`, `ORDER BY` and `LIMIT`/`OFFSET` above a block, with the computed values a sort reads or makes; |
| &nbsp;&nbsp;[`sorting.py`](../src/vortex_rdflib/pushdown/sorting.py) | `ORDER BY`: each key's distinct values ranked, the code rows sorted by their ranks; |
| &nbsp;&nbsp;[`aggregate.py`](../src/vortex_rdflib/pushdown/aggregate.py) | `COUNT`, `SUM`, `AVG`, `MIN`, `MAX` and `SAMPLE` aggregates: the block below a `Group` solved and answered; |
| &nbsp;&nbsp;[`grouping.py`](../src/vortex_rdflib/pushdown/grouping.py) | the groups of an aggregate's rows, and their counts; |
| &nbsp;&nbsp;[`partition.py`](../src/vortex_rdflib/pushdown/partition.py) | rows in groups as native columns: made, counted, made distinct and gathered by vortex-rdf's kernels; |
| &nbsp;&nbsp;[`folding.py`](../src/vortex_rdflib/pushdown/folding.py) | `SUM`, `AVG`, `MIN`, `MAX` and `SAMPLE` folded over each group; |
| &nbsp;&nbsp;[`products.py`](../src/vortex_rdflib/pushdown/products.py), [`product_folds.py`](../src/vortex_rdflib/pushdown/product_folds.py) | an aggregate over a cross product: its two sides, and the fold that never makes the pairs; |
| &nbsp;&nbsp;[`answers.py`](../src/vortex_rdflib/pushdown/answers.py) | an aggregate's answer, a column a variable, as rdflib's solutions or as codes; |
| &nbsp;&nbsp;[`renames.py`](../src/vortex_rdflib/pushdown/renames.py) | a chain of `Extend` renames and computed values, such as the names rdflib gives an aggregate's results, applied in one step; |
| &nbsp;&nbsp;[`computed.py`](../src/vortex_rdflib/pushdown/computed.py) | a computed value: the expression of a `BIND`, a `SELECT` or an `ORDER BY`, on the value layer; |
| &nbsp;&nbsp;[`blocks.py`](../src/vortex_rdflib/pushdown/blocks.py) | `FILTER`, group joins, `OPTIONAL`, `MINUS`, `EXISTS`, `VALUES`, `GRAPH`; |
| &nbsp;&nbsp;[`solution_joins.py`](../src/vortex_rdflib/pushdown/solution_joins.py) | a group join the block solver declines, hash-joined over its sides' solutions; |
| &nbsp;&nbsp;[`solution_filters.py`](../src/vortex_rdflib/pushdown/solution_filters.py) | a `FILTER` over the rows rdflib solves, its `EXISTS` decided a batch of rows at a time; |
| &nbsp;&nbsp;[`subselect.py`](../src/vortex_rdflib/pushdown/subselect.py) | sub-SELECTs, each solved once per query and active graph, and those alike once; |
| &nbsp;&nbsp;[`bgp.py`](../src/vortex_rdflib/pushdown/bgp.py) | basic graph patterns: one pattern matched whole, several handed to the planner; |
| &nbsp;&nbsp;[`planner.py`](../src/vortex_rdflib/pushdown/planner.py) | the incremental join planner: counts, the seed, each step's probes, keep-scan or hash join within the pair budget; |
| &nbsp;&nbsp;[`pushed.py`](../src/vortex_rdflib/pushdown/pushed.py) | what a FILTER hands down into a block: its conjuncts, or the codes of its rows; |
| &nbsp;&nbsp;[`tracing.py`](../src/vortex_rdflib/pushdown/tracing.py) | a BGP plan's trace events; |
| &nbsp;&nbsp;[`streaming.py`](../src/vortex_rdflib/pushdown/streaming.py) | a last join step over the pair budget, streamed (tier 1); |
| &nbsp;&nbsp;[`probes.py`](../src/vortex_rdflib/pushdown/probes.py) | probe joins and batched native probes; |
| &nbsp;&nbsp;[`matching.py`](../src/vortex_rdflib/pushdown/matching.py) | one pattern: resolved, narrowed by keeps, counted, matched, restricted; |
| &nbsp;&nbsp;[`algebra.py`](../src/vortex_rdflib/pushdown/algebra.py) | what a block holds and binds, and the graph scope it is matched in; |
| &nbsp;&nbsp;[`relation.py`](../src/vortex_rdflib/pushdown/relation.py) | code-space relations, their rows and the join kernels; |
| &nbsp;&nbsp;[`solutions.py`](../src/vortex_rdflib/pushdown/solutions.py) | turning rows into rdflib solutions; |
| [`filters/`](../src/vortex_rdflib/filters/__init__.py) | The value layer, which evaluates every expression, and `FILTER`s: splitting them into conjuncts and deciding each, over the modules: |
| &nbsp;&nbsp;[`exprs.py`](../src/vortex_rdflib/filters/exprs.py) | walking expression trees: their variables, MINUS and EXISTS, the `&&` chain; |
| &nbsp;&nbsp;[`values.py`](../src/vortex_rdflib/filters/values.py) | SPARQL 1.1's value semantics over parsed spellings: value spaces, equality, order, truth and the casts; |
| &nbsp;&nbsp;[`numeric.py`](../src/vortex_rdflib/filters/numeric.py) | numbers: their lexical forms, promotion, arithmetic, sums and averages; |
| &nbsp;&nbsp;[`dates.py`](../src/vortex_rdflib/filters/dates.py) | dateTimes and dates: their lexical forms and XML Schema's partial order; |
| &nbsp;&nbsp;[`ordering.py`](../src/vortex_rdflib/filters/ordering.py) | the one order of terms, for `ORDER BY`, `MIN` and `MAX`; |
| &nbsp;&nbsp;[`regex.py`](../src/vortex_rdflib/filters/regex.py) | XPath's regular expressions, as Python's `re` runs them; |
| &nbsp;&nbsp;[`functions.py`](../src/vortex_rdflib/filters/functions.py) | SPARQL's functions on term kinds, strings, numbers, dates and hashes; |
| &nbsp;&nbsp;[`extensions.py`](../src/vortex_rdflib/filters/extensions.py) | what rdflib's operators add to SPARQL's: equality of durations and times, arithmetic on dates; |
| &nbsp;&nbsp;[`errors.py`](../src/vortex_rdflib/filters/errors.py) | the value of an expression that has none; |
| &nbsp;&nbsp;[`compiler.py`](../src/vortex_rdflib/filters/compiler.py) | an expression compiled to a function of its variables' parsed spellings; |
| &nbsp;&nbsp;[`native.py`](../src/vortex_rdflib/filters/native.py) | the shapes vortex-rdf decides: recognized, pushed into a match as keeps, or evaluated over the codes a query produced; |
| &nbsp;&nbsp;[`columns.py`](../src/vortex_rdflib/filters/columns.py) | the numbers of a column of codes, read from the dictionary's value columns with no term decoded. |
| [`query_scope.py`](../src/vortex_rdflib/query_scope.py) | What a query learns about terms — decoded terms, the codes of constants outside the dictionary — kept for that query alone, with its cancel token and its trace; a query run during another's evaluation has a scope of its own. |
| [`trace.py`](../src/vortex_rdflib/trace.py) | The query trace (`VORTEX_RDF_TRACE_QUERY=1`): one per query, kept on its scope, and a native keep and a batch probe as its JSON. |
| [`boundary.py`](../src/vortex_rdflib/boundary.py) | Every call into vortex-rdf's store and term dictionary: the check of the query's cancel token, the trace's native events and the work counters, and the bare handles when nothing observes. |
| [`code_columns.py`](../src/vortex_rdflib/code_columns.py) | Native columns of a query's term codes, unbound values and terms outside the dictionary among them. |
| [`nodes.py`](../src/vortex_rdflib/nodes.py) | rdflib's query nodes and terms, read as rdflib answers them without its slow paths: a node's field as the dict item it is, a term told by its exact class. |
| [`terms.py`](../src/vortex_rdflib/terms.py) | Term spellings: parsing the dictionary's N-Triples strings, building the rdflib terms they stand for, and spelling rdflib terms the way the dictionary stores them. |
| [`store.py`](../src/vortex_rdflib/store.py) | The rdflib store: opening the file (memory-mapped, or loaded in memory), decoding codes to terms, and choosing which graph a query reads. |
| [`open_file.py`](../src/vortex_rdflib/open_file.py) | The file a store has open, as one record dropped on `close()`: its native handle, its layout and indexes, its graph contexts, whether some triple is in two graphs, and its term codes — the dictionary, its kind ranges and default graph's code, and the checked decode, for which a code outside the dictionary is an error. |
| [`cancel.py`](../src/vortex_rdflib/cancel.py) | A query's cancel token: `cancel_scope`, `CancelToken`, `Cancelled`, and the check the loops between native calls make. |
| [`settings.py`](../src/vortex_rdflib/settings.py) | The numbers the planner decides by (pair budget, probe fan-out, batch and chunk sizes) and every environment switch, with when each is read. |

## How the hook works

rdflib turns a query into a tree of algebra nodes (`Project`, `Filter`, `BGP`,
`LeftJoin`, ...). Before it evaluates a node, it offers the node to every
function registered in `rdflib.plugins.sparql.CUSTOM_EVALS`.

1. Creating a `VortexRdflibStore` calls
   [`register_sparql_pushdown`](../src/vortex_rdflib/pushdown/hook.py#L45), which
   registers [`_eval_part`](../src/vortex_rdflib/pushdown/hook.py#L60) as such a
   function.
2. For each node, `_eval_part` checks that the node is one it handles
   ([`_HANDLERS`](../src/vortex_rdflib/pushdown/hook.py#L26)) and has not
   been switched off (see [Switches](#switches)), and that the
   query's store is a `VortexRdflibStore` with a term dictionary (a
   Dictionary-layout).
3. If both hold, the matching handler answers the node and everything below it.
4. If not, the hook raises `NotImplementedError`. rdflib then evaluates the node
   itself, and offers the nodes below it to the hook again.

So rdflib runs the parts the hook does not support, and the hook still runs
every supported subtree below them.

**One scope per query.** rdflib offers the hook the query node itself first.
The hook opens the query's scope there
([`_eval_scoped`](../src/vortex_rdflib/pushdown/hook.py#L105)) and hands the node
back to rdflib's `evalPart`, so every node below runs inside it. With a scope
current, the hook answers a node only through a handler: `AskQuery` has one,
`SelectQuery` none, so rdflib evaluates it. A lazy result keeps the scope
current around each of its steps
([`_scoped_iterator`](../src/vortex_rdflib/pushdown/hook.py#L184)). See
[Caches and lifetimes](#caches-and-lifetimes).

| Algebra node | Handler |
| --- | --- |
| `SelectQuery`, `AskQuery`, `ConstructQuery`, `DescribeQuery`, offered first, with no scope current | [`_eval_scoped`](../src/vortex_rdflib/pushdown/hook.py#L105): opens the query's scope, then hands the node back to rdflib's `evalPart`, which offers it again |
| `BGP`, `Filter`, `LeftJoin`, `Minus`, `Graph` | [`_eval_block_node`](../src/vortex_rdflib/pushdown/blocks.py#L27) |
| `Join` | [`_eval_join`](../src/vortex_rdflib/pushdown/solution_joins.py#L52): a block, else the join of its sides' solutions |
| `ToMultiSet` | [`_eval_multiset`](../src/vortex_rdflib/pushdown/subselect.py#L53): a `VALUES` table as a block, a sub-SELECT from its solutions |
| `Project`, `Slice`, `Distinct`, `OrderBy` | [`_eval_head`](../src/vortex_rdflib/pushdown/head.py#L120) |
| `AggregateJoin` | [`_eval_aggregate`](../src/vortex_rdflib/pushdown/aggregate.py#L24) |
| `Extend` | [`_eval_renames`](../src/vortex_rdflib/pushdown/renames.py#L68): a chain of renames and computed values in one step |
| `AskQuery`, offered again inside the scope | [`_eval_ask`](../src/vortex_rdflib/pushdown/head.py#L294) |

**Plan first, decode later.** rdflib only catches `NotImplementedError` while
the hook is being called. So every handler makes all its checks, and every call
into vortex-rdf that can decline, before it returns. What it returns is a
generator that decodes results, pulls the iterators the plan created (the
pieces of a streamed join) and runs kernels; it never raises
`NotImplementedError` halfway through. What the plan leaves to rdflib is
decided before the generator exists too: the patterns of a block that a join
could not take within the [pair budget](#the-pair-budget), which rdflib joins
into each row as the generator yields it ([tier 3](#tier-3-and-the-emitter)).

**Cancellation.** [`cancel_scope(token)`](../src/vortex_rdflib/cancel.py#L47)
gives the queries started inside it a `CancelToken`, a flag any thread can
set. The query's scope keeps it, so each step of a lazy result runs under it,
the steps after the block included. The native boundary
([`boundary.py`](../src/vortex_rdflib/boundary.py)), which every call into
vortex-rdf goes through and which also traces and counts the call, checks the
token before each call, and before each answer of a batch and each chunk of a
match it pulls. The loops between calls check it too
([`check_cancelled`](../src/vortex_rdflib/cancel.py#L71)): the pieces of a
streamed join, the rows rdflib finishes, and the slices
([`_column_rows`](../src/vortex_rdflib/pushdown/relation.py#L765)) and decode chunks
([`_yield_rows`](../src/vortex_rdflib/pushdown/solutions.py#L131)) the rows of a result
are read in. `token.cancel()` then raises `Cancelled` at the next of these, so
a result whose rows are decoded as they are read stops within one decode chunk,
at most 4,096 rows. It reaches the caller; it is never handed back to rdflib.

A call into vortex-rdf that has begun runs to its end, which a cancel waits
for. None runs for long: a match of 45 million rows takes about half a second,
and the counts of a batch that each scan the store go at most
[`SETTINGS.scan_batch`](../src/vortex_rdflib/settings.py#L222) to a call.

## Working on codes

In the Dictionary layout, each term is stored once in a sorted dictionary, and
the quads refer to terms by a `u64` **code**: the term's position in that
dictionary.

- Matching a pattern (`VortexRdfStore.match_codes`) returns four code columns
  (subject, predicate, object, graph) without copying them.
- Joins, filters, `DISTINCT`, grouping and sorting all work on these integers.
- A code becomes an rdflib term only when a solution is returned. Each code is
  decoded once per query and kept until the query ends
  ([`_prime_decode_cache`](../src/vortex_rdflib/store.py#L564)). IRIs, blank
  nodes, and plain, language-tagged and `xsd:integer` literals without
  escapes (an integer `int()` reads), are made without rdflib's constructors,
  with the attributes those set; every other spelling reaches the
  constructors split once. At import, a fixed sample is built both ways, and
  if any term differs the constructors build every term
  ([`_term_builder`](../src/vortex_rdflib/terms.py#L567)).

One code is one term. Two literals are the same term only when their lexical
forms are equal (RDF 1.1 Concepts, §3.3), and the dictionary holds each as the
file writes it. rdflib's own `Literal` rewrites the form of a datatype it
converts: `"01"^^xsd:integer` as `"1"`, and `"2020-01-01T00:00:00Z"` as
`"2020-01-01T00:00:00+00:00"`, a term the file does not hold. A term the store
returns keeps the file's form
([`_as_written`](../src/vortex_rdflib/terms.py#L417)), so it is found again
wherever a query, or an application, looks it up (vortex-rdflib#134), and no
term is decoded to tell it from another.

Codes rank the terms by type, and the terms of a type by value. So each kind
of term fills one contiguous range of codes: first the default graph's empty
name, then literals, then IRIs, then blank nodes. Asking whether a code is an
IRI is a range check, with no decoding
([`KindRanges`](../src/vortex_rdflib/terms.py#L321), read once per open file:
[`Codes.kind_ranges`](../src/vortex_rdflib/open_file.py#L48)). Among the
literals, each datatype and each language has a range of its own, with its
numbers, dates or texts in ascending order: the integers below 300 are one
range of codes too.

Much of the integer work runs inside vortex-rdf ("natively") instead of in
Python:

- A **keep** is a constraint passed along with a match or a count
  (`match_codes(..., keep=...)`): a code range, several ranges or a code set
  per position ([`keeps.py`](../src/vortex_rdflib/keeps.py)). Rows outside it
  are dropped inside vortex-rdf and never reach Python.
- Joins use `U64Column.join_indices` and `take`, and `equal_rows` for the
  second shared variable on.
- `DISTINCT` uses `U64Column.distinct`, and group counts use
  `U64Column.value_counts`.

[vortex-rdf primitives](#vortex-rdf-primitives) lists where each one is used.

## Blocks, relations and heads

The hook reads a supported part of a query as a **head** on top of a **block**.

A block is a subtree made of these nodes:

```text
block := BGP
       | Filter(block)
       | Join(side, side)
       | LeftJoin(side, side, expr)
       | Minus(side, side)
       | ToMultiSet(values)
       | Graph(block)
       | Union(side, side)
side  := block
       | ToMultiSet(sub-SELECT)
```

A sub-SELECT is a leaf beside a group, or alone where every row is read —
below an aggregate, or a head that sorts or deduplicates — and never below a
`Graph`
([Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)).
A `Union` is a block only where every row is read ([UNION](#union)).

[`block`](../src/vortex_rdflib/pushdown/algebra.py#L274) converts a subtree into a
typed block before any work starts: the conversion is the check against this
grammar, and each block knows the variables it mentions, binds and may leave
unbound. [`_solve_block`](../src/vortex_rdflib/pushdown/blocks.py#L80) then solves it by its kind's solver
([`_SOLVERS`](../src/vortex_rdflib/pushdown/blocks.py#L1127)). The result is a
[`Relation`](../src/vortex_rdflib/pushdown/relation.py#L36): the variables it binds
(its schema) and a body of codes, which is either

- **columns**: zero-copy views of a native match or a native join, or
- **rows**: Python tuples of codes, where `None` means the variable is unbound.

The head is what rdflib puts above a block:

- `Slice? → Distinct? → Project → OrderBy? → block`, with computed `Extend`
  nodes between an `OrderBy` and its block ([ORDER BY](#order-by)), read by
  [`_plan_head`](../src/vortex_rdflib/pushdown/head.py#L57) and run by `_eval_head`;
- `AggregateJoin(Group(block))`, run by `_eval_aggregate`;
- `AskQuery(Project(block))`, run by `_eval_ask`.

## Returning solutions

[`_yield_rows`](../src/vortex_rdflib/pushdown/solutions.py#L131) turns code rows into
rdflib solutions, lazily:

- It reads the rows in chunks that grow from 64 to 4096 rows
  ([`SETTINGS.chunk_start`](../src/vortex_rdflib/settings.py#L229)), and checks the
  query's cancel token before each one.
- For each chunk, it decodes the codes the query's cache does not hold yet in
  one `TermDict.decode_many` call.
- It builds each solution as a
  [`_Solution`](../src/vortex_rdflib/pushdown/solutions.py#L19), an rdflib
  `FrozenBindings` that takes its bindings without copying them, and whose
  `get` and `project` read them without `Mapping`'s type checks.

A consumer that stops early, such as a `LIMIT` or an `EXISTS` that found a
match, never decodes the rows it did not read. Columns are turned into Python
tuples one slice at a time, for the same reason, each slice followed by a check
of the cancel token
([`_column_rows`](../src/vortex_rdflib/pushdown/relation.py#L765)).
[`Store.triples`](../src/vortex_rdflib/store.py#L265), which rdflib's own
evaluator calls for the nodes the hook leaves to it, reads and decodes its
match in the same chunks.

## A worked example

```sparql
SELECT DISTINCT ?o WHERE {
  ?s <p> ?m .
  ?m <p> ?o .
  FILTER(isIRI(?o))
}
LIMIT 5
```

rdflib translates this into the tree below, which the hook reads as a head
over a block:

```text
SelectQuery                    ← opens the query's scope, then rdflib evaluates it
└─ Slice(0, 5)                 ┐
   └─ Distinct                 │  head   (_plan_head)
      └─ Project(?o)           ┘
         └─ Filter(isIRI(?o))  ┐  block  (_solve_block → Relation)
            └─ BGP(?m <p> ?o,  │
                   ?s <p> ?m)  ┘
```

The hook opens the query's scope at `SelectQuery` and hands that node back to
rdflib's `evalPart`. The hook has no handler for it, so rdflib evaluates it and
offers `Slice` next. The hook takes `Slice` and everything below it, in one
call:

1. `_plan_head` splits off `Slice → Distinct → Project` and passes the
   `Filter` to `_solve_block`.
2. `isIRI(?o)` uses a single variable, and vortex-rdf can decide it: all IRIs
   are one code range. It becomes a keep on the pattern that binds `?o`
   ([`restrict`](../src/vortex_rdflib/pushdown/matching.py#L448)).
3. Both patterns are counted. They differ only in their variable names, so
   they are the same quad pattern and one count serves both.
4. `?m <p> ?o` is matched with its keep: only rows whose object is an IRI come
   back, and no term is decoded to find them. `?s <p> ?m` has no keep, so it is
   matched separately.
5. The two sides are about the same size, so they are joined in one go rather
   than row by row: a native join on `?m`
   ([`_join_columns`](../src/vortex_rdflib/pushdown/relation.py#L462)). The block's
   relation has the schema `(?m, ?o, ?s)`.
6. The head works on codes: `Project` keeps the `?o` column, `Distinct` drops
   duplicate codes natively, and `Slice` takes the first five rows.
7. Decoding comes last: one `decode_many` call for five codes, then five
   solutions.

## Basic graph patterns

**Shape:** `BGP(triples)`. Terms can be variables, blank nodes (which act as
variables), IRIs and literals.

```sparql
SELECT ?s ?o WHERE { 
  ?s <p> ?m . 
  ?m <p> ?o . 
}
```

[`_solve_bgp`](../src/vortex_rdflib/pushdown/bgp.py#L13) matches a single
pattern directly. Its columns become the relation without being copied into
Python ([`_rel_from_pattern`](../src/vortex_rdflib/pushdown/matching.py#L646)).

A pattern that repeats a variable, as in `?x <p> ?x`, holds only the rows where
the variable's positions have the same code. Those are usually few of the
predicate's: 29 of the 3.3 million `follows` of WatDiv 10M. The pattern is read
in chunks of [`SETTINGS.piece_rows`](../src/vortex_rdflib/settings.py#L187)
(8,192) rows, of the columns its variables take alone, and the columns of a
chunk are compared natively (`U64Column.equal_rows`), so the rows that differ
never become Python objects
([`variable_chunks`](../src/vortex_rdflib/pushdown/matching.py#L304),
[`_match_repeated`](../src/vortex_rdflib/pushdown/matching.py#L283)). Reading a
row only to drop it costs about an eighth of joining it, so a join step probes
such a pattern only when it counts more than 800 times the relation's rows, not
100 times ([`Pattern.fanout`](../src/vortex_rdflib/pushdown/matching.py#L93)).

Several patterns go to
[`_join_incremental_bgp`](../src/vortex_rdflib/pushdown/planner.py#L123), which plans
the join from the pattern sizes:

1. **Resolve.** [`_pattern_terms`](../src/vortex_rdflib/pushdown/matching.py#L369)
   turns each triple pattern into a quad pattern: the bound terms as their
   dictionary codes, `None` for variables, and the graph of the current scope
   (see [Named graphs](#named-graphs)). The query looks each term up once
   ([`_coded`](../src/vortex_rdflib/pushdown/matching.py#L422)), so vortex-rdf
   parses no term per count, match or probe, and answers a pattern of codes
   from a located run where one serves it; a term the dictionary lacks leaves
   the pattern unsatisfiable, counted and matched by no call. It is held as a
   [`Pattern`](../src/vortex_rdflib/pushdown/matching.py#L31), which the steps below
   fill in: its keep, its count, its match.
2. **Count.** [`_count_patterns`](../src/vortex_rdflib/pushdown/planner.py#L31) asks
   vortex-rdf how many quads each pattern selects (`count_quads`). The
   pattern's keep narrows the count where a bound subject's rows or a
   `secondary-by-copy` run settle the keep
   ([`_counts_keep`](../src/vortex_rdflib/pushdown/matching.py#L187)). A subject
   range tests every row of a run (vortex-rdf/vortex-rdf#326), and a scan or a
   run read by reference tests the keep on each row it reaches, so those
   patterns are counted without it.
   A count is much cheaper than a match, since no columns come
   back. Patterns with more bound terms are counted first — the point patterns
   (a bound subject, or a pattern a secondary index serves) one at a time —
   and a count of zero ends the block before anything is matched. A pattern
   that counts at most [`SETTINGS.probe_fanout`](../src/vortex_rdflib/settings.py#L180)
   (100) rows marks every pattern not yet counted that shares a variable with
   it: those join after it, so planning does not count them. When one's turn
   comes, it is counted only as far as the probe-or-match decision needs,
   capped at `running × 100 + 1`, `running` being the rows of the relation so
   far ([`_count_pattern`](../src/vortex_rdflib/pushdown/matching.py#L156)): a capped
   answer means probe. When enough patterns need a scan, they are counted
   together in one `count_quads_many` call, which runs them concurrently.
3. **Share.** Patterns that resolve to the same quad pattern share one count
   and one match, unless filters narrow them differently or only one of them
   repeats a variable
   ([`_pattern_key`](../src/vortex_rdflib/pushdown/matching.py#L140)); their
   counts without the keep are shared still.
4. **Seed.** The smallest counted pattern is matched first and becomes the
   running relation. A pattern that repeats a variable ranks by an eighth of
   its count: its rows are compared natively, and only those that agree become
   the relation's ([`Pattern.size`](../src/vortex_rdflib/pushdown/matching.py#L98)).
5. **Extend.** Each next step takes the smallest remaining pattern that shares
   a variable with the relation (with none sharing one, the smallest that a
   FILTER's `?a = ?b` links to it, see [Equality joins](#equality-joins), or
   else the smallest one overall, for a cross product; an uncounted pattern
   ranks last). A pattern whose variables the relation all binds goes ahead of
   it once reading that one costs no more than the step it goes ahead of
   ([`_next_pattern`](../src/vortex_rdflib/pushdown/planner.py#L613)): it adds no
   variable and no row, and the rows it drops are carried into no later step.
   The step joins its pattern in one of three ways:
   - **Probe join** ([`_probe_join`](../src/vortex_rdflib/pushdown/probes.py#L322)),
     when the relation is at least
     [`SETTINGS.probe_fanout`](../src/vortex_rdflib/settings.py#L180) (100) times
     smaller than the pattern's count and each probe is a point lookup (a
     bound subject, or a pattern a secondary index serves:
     [`OpenFile.point_lookup`](../src/vortex_rdflib/open_file.py#L107)). The pattern is
     never matched as a whole. Instead, each row's codes are filled into the
     pattern's variables, and that narrower pattern of codes (a **probe**) is
     matched; a row holding a constant the store lacks has none. Probes that
     return rows read by reference go in one batch, as probes that scan do,
     from two on a file-backed store and three in memory
     ([`_batches`](../src/vortex_rdflib/pushdown/probes.py#L112)): a
     `secondary-by-reference` index, on a file with no `secondary-by-copy`
     one, lists the matched rows' ids, and each row is read from the base at
     its id
     ([`OpenFile.reads_by_reference`](../src/vortex_rdflib/open_file.py#L113)).
     So do the counts by reference that bind both predicate and object: each
     checks one on the rows of the other's run, read from the base at their
     ids, every row for a COUNT's last join and up to the first that passes
     for an `EXISTS` probe capped at one row
     ([`_reads_by_reference`](../src/vortex_rdflib/pushdown/probes.py#L132)).
     Other probes are sent one by one: while the file is in the page cache,
     and always in memory, a loop of them takes less time than a batch at any
     count. Once one had to wait for the disk, the rest go in one batch, which
     overlaps their reads
     ([`_until_the_disk`](../src/vortex_rdflib/pushdown/probes.py#L200)). The
     process's count of major page faults tells, looked at after the first
     [`SETTINGS.first_lookups`](../src/vortex_rdflib/settings.py#L206) (4)
     probes, then after 8 more, 16 more, and so on; Windows has no such
     count, and there all go one by one. A
     batch is one `match_codes_many` call (`count_quads_many` for counts),
     which runs its probes concurrently and whose answers are pulled as the
     join reaches them
     ([`_run_probes`](../src/vortex_rdflib/pushdown/probes.py#L176)). A probe with
     no free variable is a count capped at one row, and its row stands once
     when the triple is there: in a single graph, and under a union default
     graph, which is a set of triples however many graphs hold one. A probe
     with free variables under the union keeps one row of each run of equal
     triples, as every match over the union does (a pattern's `distinct`,
     [`vortex_rdflib.union`](../src/vortex_rdflib/union.py)). A probe's answer
     extends its row whole, the rows zipped from the answer's columns, unless a
     returned row has something to check: a variable the pattern repeats, a
     keep column, or a row predicate.
   - **Keep-scan** ([`_keep_scan`](../src/vortex_rdflib/pushdown/planner.py#L840)),
     when the relation is that much smaller but each probe would scan the
     store: the pattern is matched once, narrowed to the codes the relation
     binds (see [Keep-scans](#keep-scans)).
   - **Hash join** otherwise: the pattern is matched once and joined
     ([`_hash_join`](../src/vortex_rdflib/pushdown/relation.py#L431)). When
     the two sides share a variable,
     [`_join_columns`](../src/vortex_rdflib/pushdown/relation.py#L462) pairs the rows
     with the native `join_indices` and gathers the columns with `take`, so
     the result stays columnar. Of several shared variables, it pairs the rows
     on the one that makes the fewest pairs
     ([`_join_variables`](../src/vortex_rdflib/pushdown/relation.py#L508)) and keeps
     the pairs that agree on the others (`U64Column.equal_rows`). A side held as
     rows — a probe step's rows — first becomes native columns
     ([`_columnar_sides`](../src/vortex_rdflib/pushdown/relation.py#L392)),
     unless its rows hold a code outside the dictionary or an unbound
     variable, which a `u64` column cannot. The other cases (a cross product,
     rows that stay rows) use the Python hash join
     [`_join`](../src/vortex_rdflib/pushdown/relation.py#L587).

   A step tries its ways in order, one function each
   ([`_tiers`](../src/vortex_rdflib/pushdown/planner.py#L695)), until one joins
   within the pair budget: a probe join whose rows pass a quarter of the
   budget is planned again as a keep-scan, and the last step, where it shares a
   variable, streams once the others are over the budget (tier 1, below).

A literal that a join puts in subject or predicate position is not an error:
the pattern simply matches nothing, as with `Store.triples()`. The same holds
for any term vortex-rdf's parser refuses, in any position and the graph's name
included (`<http://x/%zz>`, a relative IRI, a lone surrogate, a language tag
BCP 47 refuses): it is no term of the file. A pattern's lookup answers that
as it answers a term the dictionary lacks
([`code_of`](../src/vortex_rdflib/boundary.py#L99)). Where there is no
lookup — a store that reads no codes, and `Store.triples()` — a common
spelling is decided locally
([`spelling_verdict`](../src/vortex_rdflib/terms.py#L277)), an ASCII one
against forms of ASCII alone, which scan faster; any other by vortex-rdf's
own parser, once per pattern
([`any_refused`](../src/vortex_rdflib/boundary.py#L131)); `Store.triples()`
asks only once vortex-rdf has refused the pattern, which it does before
reading a row.

**Left to rdflib:** property paths and RDF-star quoted triples, which
`_pattern_terms` declines.

### The pair budget

A join can make as many rows as the product of its sides. The pair budget,
[`SETTINGS.pair_budget`](../src/vortex_rdflib/settings.py#L174), bounds the pairs one
join step of a BGP builds at once: 16,777,216 unless `VORTEX_RDF_PAIR_BUDGET`
sets another value (see [Switches](#switches)). A step is guarded before it is
built:

- **Hash join.** A step whose sides' rows multiply to no more than the budget
  cannot pass it, and is built uncounted. Past that product bound, the
  columnar join gives `join_indices` the budget as its `max_pairs`
  ([`_join_columns`](../src/vortex_rdflib/pushdown/relation.py#L462)), so the kernel
  counts the pairs natively before it builds any. A step that counts more
  than the budget is refused (`JoinTooLarge`) and raises
  [`OverBudget`](../src/vortex_rdflib/pushdown/relation.py#L348) with that count
  before any pair exists; one within it is built in the same call. The pairs
  are those on one shared variable, the one that makes the fewest: the others
  only drop some of them. A join of Python rows counts the pairs of its first
  shared variable natively first
  ([`_hash_join`](../src/vortex_rdflib/pushdown/relation.py#L431):
  `U64Column.join_count`, no pair built), which is an upper bound when it
  shares several.
- **Probe join.** It has no pairs to count, so it stops once its rows pass a
  quarter of the budget. It drops the rows it made and the batch it is pulling,
  which aborts the probes still in flight, and the step is planned again as a
  keep-scan.
- **Keep-scan.** It stops once its match passes the budget.

A step over the budget is traced as `bgp_over_budget` and is not built.

### Over the budget

A step over the budget, or a last step on a pattern too large to read whole,
goes to the first of three tiers that takes it.

1. **Stream** (tier 1,
   [`_streamed_step`](../src/vortex_rdflib/pushdown/streaming.py#L99)). The last step,
   when it shares a variable with the relation, is gathered a piece at a time.
   The side with fewer rows is grouped on the shared variable
   (`U64Column.groups`), and the other side is fed through the groups in slices
   of at most [`SETTINGS.piece_rows`](../src/vortex_rdflib/settings.py#L187) rows
   ([`_slices`](../src/vortex_rdflib/pushdown/relation.py#L579), `U64Column.slice`). A
   pattern that is not read yet and counts more rows than both the budget and
   the relation, or whose keep-scan came back over the budget, is not matched
   whole. The first of these is chosen on the pattern's size alone, before any
   pair is counted, and traces no `bgp_over_budget`. The relation is grouped,
   and the pattern is fed in chunks of at most `SETTINGS.piece_rows` rows from
   `match_code_chunks`, narrowed by its native keep; a pattern that repeats a
   variable, in the rows of its chunks that agree
   ([`variable_chunks`](../src/vortex_rdflib/pushdown/matching.py#L304)). That
   needs a pattern with no deferred restriction
   ([`_read_in_chunks`](../src/vortex_rdflib/pushdown/streaming.py#L168),
   [`_chunkable`](../src/vortex_rdflib/pushdown/streaming.py#L178)).
   [`_gather_pieces`](../src/vortex_rdflib/pushdown/streaming.py#L20) gathers a piece
   when it is pulled: `CodeGroups.count` gives the pairs of a slice or chunk,
   one over the budget is halved (a single row is gathered whole, its pairs
   being rows of the grouped side, which is held already), and
   `CodeGroups.gather` fills the columns of the pairs. With several shared
   variables, the groups are those of the one that makes the fewest pairs (of
   the first, for a pattern fed in chunks), and a piece keeps its rows that
   agree on the others.
2. **Reorder** (tier 2,
   [`_step`](../src/vortex_rdflib/pushdown/planner.py#L241)). Any other step is put
   back, and another one goes first, which may leave few enough rows for it. A
   step works on a copy of its pattern and keeps it only once it completes, so
   the pattern is as it was planned: unread, with its match left in the memo
   when the step read it whole (a keep-scan's match, narrowed by the relation's
   codes, is never memoized:
   [`_keep_scan`](../src/vortex_rdflib/pushdown/planner.py#L840)). The first of
   these that fits in the budget goes first:

   - **Another pattern** that shares a variable with the relation
     ([`_candidates`](../src/vortex_rdflib/pushdown/planner.py#L268)). They are
     tried one after the other, in the order of the steps, each counted and
     joined as any step's pattern is.
   - **A group of patterns**
     ([`_join_group`](../src/vortex_rdflib/pushdown/planner.py#L379)), joined with
     each other before the relation. Where the relation binds `?city`,
     `?person :livesIn ?city` may make too many rows, and
     `?person :livesIn ?city . ?person :plays "chess"` few. A group is a
     pattern that was put back and every pattern linked to it, directly or
     through others, by variables the relation does not bind
     ([`_groups`](../src/vortex_rdflib/pushdown/planner.py#L360)). It is planned
     as a BGP of its own, within the same budget, and the relation is then
     hash-joined with its rows on every variable the two share. As the last
     step, it streams once that join is over the budget
     ([`_streamed_join`](../src/vortex_rdflib/pushdown/streaming.py#L126)).

   The patterns put back are tried again after the step that completes.
3. **Let rdflib finish** (tier 3,
   [`_finish_with_rdflib`](../src/vortex_rdflib/pushdown/solutions.py#L77)). When none
   of the patterns still to join fits, alone or in a group, they stay with
   rdflib: for each row of the relation so far, rdflib's `evalBGP` joins them,
   the pattern with the fewest unbound terms first
   ([`_most_bound_first`](../src/vortex_rdflib/pushdown/solutions.py#L97)). It reads
   them through `Store.triples`, which reads a pattern of more than
   [`SETTINGS.triples_chunk_rows`](../src/vortex_rdflib/settings.py#L247) (16,384) rows
   from vortex-rdf in chunks of that many. Tier 3 has conditions, below.

### Streamed rows

The relation of a streamed step has neither columns nor rows. Its body is
**pieces** ([`Relation`](../src/vortex_rdflib/pushdown/relation.py#L36)): an iterator
of column tuples, consumed once. A consumer that reads its rows as they come
(the emitter, `DISTINCT`, `COUNT`, `ASK`) pulls a piece at a time and lets each
go before the next is gathered
([`_piece_rows`](../src/vortex_rdflib/pushdown/relation.py#L750)), so a streamed join
holds one piece, besides its grouped side and the side it feeds through the
groups, which is held too unless it is a pattern fed in chunks. A `LIMIT` or an
`ASK` stops pulling after the piece it needs, and closing the rows closes the
pieces, which releases what feeds them. A consumer that holds rows (`ORDER BY`,
group joins, `OPTIONAL`, `MINUS`, `EXISTS`) drains the pieces into rows first
([`_rows_of`](../src/vortex_rdflib/pushdown/relation.py#L130)), and the relation keeps
them as its body.

### Keep-scans

When the relation is far smaller than a pattern but each probe would scan the
store, probing per row would scan it once per row.
[`_keep_scan`](../src/vortex_rdflib/pushdown/planner.py#L840) matches the pattern once
instead. For each variable the pattern shares with the relation, the
relation's distinct codes, ascending, become a native keep at every position
the variable takes
([`_set_native_keep`](../src/vortex_rdflib/pushdown/matching.py#L510)), on top of any
keep the pattern has. The match leaves out only the rows that no row of the
relation can join, and the step joins it as a hash join does, under the same
budget. A pattern whose count is over the budget, or was stopped at its cap, is
matched only up to one row past the budget: a match that reaches that is over
the budget, and is dropped.

The one-pattern right side of an `OPTIONAL` or of a lazy group join follows
the same rule (see
[OPTIONAL, MINUS and group joins](#optional-minus-and-group-joins)), without
the budget on the match: a block's joins have none. An `EXISTS` keeps its
probes: each is a count capped at one row, which holds no row and stops once
it finds one. By reference, where it binds predicate and object, it reads rows
from the base at their ids until one passes, so those batch as reads by
reference do. A batch of probes
that each scan is given a lookahead of
[`SETTINGS.scan_lookahead`](../src/vortex_rdflib/settings.py#L217) (one per core,
eight at most): the native layer runs at most twice that many ahead of the
pulls ([`_in_a_batch`](../src/vortex_rdflib/pushdown/probes.py#L235)). A batch
of point lookups, by reference too, names no lookahead and runs under the
binding's default (twice the machine's parallelism, and at least 64).

### Tier 3 and the emitter

rdflib extends a row only where the rows go straight to the emitter
([`_yield_solutions`](../src/vortex_rdflib/pushdown/solutions.py#L57)). The `stream`
flag says so, and [`_solve_block`](../src/vortex_rdflib/pushdown/blocks.py#L80)
hands it down to the BGP.
[`_eval_block_node`](../src/vortex_rdflib/pushdown/blocks.py#L27) sets it;
[`_eval_head`](../src/vortex_rdflib/pushdown/head.py#L120) sets it unless the head
has an `ORDER BY` or a `DISTINCT`. A `FILTER` passes it on unless it holds an
`EXISTS` ([`_solve_filter`](../src/vortex_rdflib/pushdown/blocks.py#L257)), and
`GRAPH` passes it on. A group join, `OPTIONAL`, `MINUS`, an aggregate and an
`ASK` do not. Tier 3 also needs the block to be matched in the graph the
context has made active, which is the graph `evalBGP` reads, and every variable
a `FILTER` conjunct reads to be bound by the rows rdflib extends: a pushed
conjunct has narrowed them already, and the `FILTER` tests its others on them
first. A conjunct over a variable only the remaining patterns bind sends the
`FILTER` back to rdflib.

**The residual hand-back.** Where tier 3 is refused, a step over the budget
that no tier takes raises `NotImplementedError` while the query is planned.
rdflib evaluates the node and offers the nodes below it to the hook again, so
the BGP arrives alone, as a block that goes straight to the emitter, and tier 3
applies. Each node offered again re-plans up to the over-budget step.

## FILTER

**Shape:** `Filter(expr, block)`. rdflib merges all `FILTER`s of a group into
one node above the whole group, joined with `&&`.

```sparql
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT ?s ?v WHERE {
  ?s <p> ?v .
  FILTER(datatype(?v) = xsd:integer && ?v < 100)
}
```

### SPARQL semantics

An expression has one evaluation, whatever clause it stands in: a `FILTER`, a
`HAVING`, a `BIND`, a `SELECT` expression, an `ORDER BY` key and an aggregate's
argument are compiled by one compiler
([`compiler.py`](../src/vortex_rdflib/filters/compiler.py)) over one value
layer, and follow SPARQL 1.1 (§17) where rdflib does not. The native
predicates and the folding of constant subexpressions answer as it does. So
an expression gives one answer with its constants written in it or bound by a
`VALUES`, a `BIND`, a sub-SELECT or `initBindings`, and a value computed in one
clause is that value in the next: an infinite sum of a sub-SELECT is a number
to the `FILTER` above it, and the data's own `"INF"^^xsd:double` to a pattern.

That covers a FILTER whose block the hook hands back to rdflib, such as a join
over the pair budget: rdflib solves the pattern, and the hook tests each of
its rows from the row's own terms
([`filtered`](../src/vortex_rdflib/pushdown/solution_filters.py#L128)), so the
answer does not depend on which route solved the pattern; the query trace
records it as a `filter_over_rdflib_rows` event naming the node rdflib solved
(`algebra_node`). A query's `HAVING` over an aggregate the hook answers is
decided over codes instead ([HAVING](#having)). The FILTER's `EXISTS` conjuncts
are decided a batch of rows at a time (see
[FILTER (NOT) EXISTS](#filter-not-exists)). Every route reads a term as the
data writes it.

rdflib's semantics remain wherever rdflib evaluates:

- the hook switched off (`VORTEX_RDF_DISABLE_PUSHDOWN=1`), its compiler
  switched off (`VORTEX_RDF_FILTER_FAST=0`), or the node left out of
  `VORTEX_RDF_PUSHDOWN_OPS`;
- a node the hook hands back, other than a FILTER over its rows, and the nodes
  listed under [What stays with rdflib](#what-stays-with-rdflib);
- an expression that holds an `EXISTS` below its top-level `&&`, or a call that
  makes a new value each time (`RAND`, `UUID`, `STRUUID`, `BNODE`);
- an application's function registered to take the expression unevaluated
  (`register_custom_function` with `raw=True`), a replacement of one of
  rdflib's casts among them.

Any other function an application registers is called with its operands' terms,
as rdflib calls it, and its answer is an operand like any other. It is taken to
be a function: a `FILTER`, an `ORDER BY` and an aggregate call it once for the
terms it is given. A `BIND` or a `SELECT` expression calls it for each
solution, as `ex:newId()` may be meant to differ.

SPARQL 1.1 names no operator for the values of `xsd:time`, the durations,
`xsd:gYear` and the other `g` types, `xsd:anyURI`, the binary and the
string-derived types, and lets an implementation add them (§17.3.1). Those
rdflib adds are kept, by asking its operators
([`extensions.py`](../src/vortex_rdflib/filters/extensions.py)): equality by
value (`"PT48H"^^xsd:dayTimeDuration = "P2D"^^xsd:dayTimeDuration`), and the
sums and differences of dates, times and durations (`NOW() -
"P30D"^^xsd:dayTimeDuration`), their results spelled as XML Schema's canonical
forms. Such values have no order and no effective boolean value, and cast to
`xsd:string` alone, each else an error.

Where rdflib and the specification part ways:

| Expression | rdflib | SPARQL 1.1, and the hook |
|---|---|---|
| `A && B` with `A` an error and `B` false | error | false (`E && F = F`) |
| `&&`, `\|\|` with an unbound variable as an operand | error, before any operand is tested | the truth tables: `T \|\| E = T`, `F && E = F` |
| `sameTerm`, `IN`, `=` with a comparison's value (`?a < ?b`) | no match | the `xsd:boolean` term `true` or `false` |
| `A IN (B, …)` | term identity (`1 IN (1.0)` is false); an erring comparison is no match | `A = B \|\| …`: value equality, an error when no comparison holds and one errs; `NOT IN` is its negation |
| `=`, `!=` between a literal of an unknown datatype, or an ill-typed one, and another literal | false, `!=` true | true for the same term; false when exactly one has a language tag; otherwise an error |
| `<`, `>`, `<=`, `>=` across kinds: a string and a number, a boolean, a date, a language-tagged string, an unknown datatype | ordered by datatype IRI | an error |
| `<`, `>`, `<=`, `>=` with NaN | `NaN < 5` is true | false: NaN is less than, equal to and greater than nothing |
| an ill-typed literal (`"300"^^xsd:byte`, `" 7"^^xsd:integer`) in an ordering or a sum | compared or summed as the number it reads, or ordered by datatype IRI | an error, in the data and in the query alike |
| `+`, `-` | Python's arithmetic on rdflib's values; a decimal sum is not equal to an integer | XPath's: both operands promoted to the wider of integer, decimal, float and double; anything but a number is an error |
| a sum, product or quotient that is infinite or NaN | `"inf"^^xsd:double`, which is no double, so nothing reads it as a number again | `"INF"^^xsd:double` |
| `*`, `/` | a decimal, or a double with a float or double operand: `2 * 3` is `"6"^^xsd:decimal`, `xsd:float(7) / 3` is `"2.333333333333333333333333333"^^xsd:decimal`; a division by zero is an error | XPath's: promoted as `+` and `-` are, so `2 * 3` is the integer 6 and `xsd:float(7) / 3` the float `"2.3333333"`; a quotient of two integers is a decimal, to 28 digits as rdflib divides; a float or a double divided by zero is an infinity, or NaN for 0 / 0 |
| an `ORDER BY` key that errs (`ORDER BY (1 / ?v)` where `?v` is 0) | the sort fails (`TypeError`) | ordered as an expression with no value: first, and last under `DESC` |
| `ORDER BY`, `MIN` and `MAX` over values rdflib's comparator does not order ([The order of terms](#the-order-of-terms)) | an exception for a decimal beside a NaN; for others, such as the numbers 5 (a byte) and 3 (an integer) beside a date, an answer that depends on the order of the rows | one order of all terms, the same for any order of the rows |
| `MIN` and `MAX` of IRIs | a plain literal with the IRI's text | the IRI |
| an `xsd:float` against a decimal or an integer | compared as doubles | the float holds single precision, and the other operand is rounded to one (`"0.1"^^xsd:float = 0.1`) |
| `langMatches` with a language-tagged range (`"de-CH"@fr`) | its lexical form | an error |
| a string function over language tags that differ in case (`CONTAINS("Bob"@en, "o"@EN)`) | incompatible arguments, an error | one tag: tags compare case-insensitively (RDF 1.1) |
| `STR` of a blank node | its label | an error |
| `REGEX` with an invalid pattern (`"("`, `"a{2,1}"`) | the query raises | an error, so no row passes, under `!` either |
| `REGEX` with a language-tagged pattern or flags (`"a"@en`) | its lexical form | an error: both are simple literals |
| `xsd:dateTime` and `xsd:date` with and without a timezone | compared as written (`"2020-01-03T00:00:00"` is less than `"2020-01-01T00:00:00Z"`) | XML Schema's partial order: within 14 hours the comparison is an error, as the W3C suite's open-world date-1 and date-2 expect; further apart, ordered on the time line |
| effective boolean value of NaN, an ill-typed number or an ill-typed boolean (`"TRUE"^^xsd:boolean`) | true, or an error | false |
| effective boolean value of an unknown datatype, a date or an IRI | rdflib's | an error |
| `isNumeric` of an ill-typed number | true | false |
| `REGEX` flags `x` and `q` | ignored | XPath's: `x` drops the pattern's whitespace, `q` matches it literally |
| a conjunct with no variable (`"5" > 3`) | rdflib folds it | the rules above |
| `xsd:integer`, `xsd:decimal`, `xsd:float`, `xsd:double`, `xsd:boolean` of a string | Python's readers: `"1_0"` is 10, `"inf"` infinity, `"TRUE"` true | the type's lexical space, after whitespace collapse: all three are errors |
| `xsd:dateTime` of a string | rdflib's date parser: `"2020-01-01"` is its midnight, hour 24 an error | the lexical space: a date is an error, hour 24 the next midnight |
| a cast between numbers and booleans (`xsd:integer(1.9)`, `xsd:float(true)`, `xsd:boolean(5)`) | an error | XPath's: 1, 1.0 and true |
| `xsd:float` | double precision | single precision: `xsd:float("16777217")` is 16777216 |
| `xsd:decimal` of a float or a double | its lexical form read as a decimal: 0.1 for `"0.1"^^xsd:double`, an error for `"1e100"^^xsd:double` | the decimal it holds exactly: `"0.1"^^xsd:double` is 0.1000000000000000055511151231257827021181583404541015625 |
| a cast of an ill-typed literal (`" 7"^^xsd:integer`) or a language-tagged one (`"5"@en`) to a number or a boolean | its lexical form, read with Python | an error |
| `xsd:dateTime` of an `xsd:date` | an error | its midnight |
| `xsd:string` of a language-tagged literal | the literal, with its tag and `xsd:string` both (`DATATYPE` of it raises) | its lexical form, an `xsd:string`, as Oxigraph gives (SPARQL 1.1's table has no tagged literals) |
| unary `-`, `+`, and `ABS` of a float | a double | a float |
| `CEIL`, `FLOOR`, `ROUND` of an infinity or NaN | the query raises | the operand |
| `CEIL`, `FLOOR`, `ROUND` of a type derived from `xsd:integer` | that type | `xsd:integer`, the type XPath promotes it to |
| `YEAR`, `MONTH`, `DAY`, `HOURS`, `MINUTES`, `SECONDS`, `TIMEZONE`, `TZ` of a dateTime Python does not read (`"-0044-03-15T00:00:00Z"`, a year past 9999, hour 24) | the query raises | its parts: the year -44, 12020, the next day at 0 hours |
| `TIMEZONE` of `Z` and of `+05:30` | `P0D`, `PT5H` | `PT0S`, `PT5H30M` |
| `SUBSTR` with a start below 1 (`SUBSTR("abc", 0, 2)`) | characters from the end, as Python slices | `"a"`: XPath counts positions from 1, those outside the string included |
| `SUBSTR` with a start that is no integer (`1.5`, `"1"`) | the query raises | an error |
| `REPLACE` with `$0`, with `$1` where the pattern has no group, and with a backslash that escapes neither `$` nor itself | a NUL character, or the query raises | the match, nothing, and an error |
| `CONCAT()` | an error | `""` |
| `STRDT`, `STRLANG` and `IRI` of any term | the term's string | an error for anything but a simple literal (and an IRI, for `IRI`) |
| `STRLANG` with an ill-formed tag (`"a b"`) | the query raises | an error |
| `MD5` and the other hashes of a tagged literal | the hash of its lexical form | an error |
| a numeric function of an ill-typed number (`ABS("abc"^^xsd:integer)`) | the query raises | an error |

[`tests/test_filter_spec.py`](../tests/test_filter_spec.py) checks each row
above `-`, and [`tests/test_functions.py`](../tests/test_functions.py) those
below and every other function of SPARQL's over terms of every kind, in a
`BIND`, a `SELECT`, an `ORDER BY` and a `FILTER`.
[`tests/test_expressions.py`](../tests/test_expressions.py) puts one expression
in every clause, and binds its constants in every way. The FILTER tests of the
W3C SPARQL test suite are checked too
([`tests/data/w3c_filter_cases.json`](../tests/data/w3c_filter_cases.json)).
The expected answers are Oxigraph's,
an engine that passes that suite, on every expression and term of the test
matrices ([`tests/oracle.py`](../tests/oracle.py)), except where Oxigraph
itself departs from the specification; that module lists each departure, and
the table above answers each from the specification.

A `REGEX` or `REPLACE` pattern that XPath accepts but Python's `re` cannot
compile, such as a category escape (`\p{Lu}`) or a repetition count past `re`'s
limit, cannot be evaluated here: the query raises, as with rdflib, where a row
is tested.

### Splitting into conjuncts

[`_solve_filter`](../src/vortex_rdflib/pushdown/blocks.py#L257) calls
[`analyze_filter`](../src/vortex_rdflib/filters/__init__.py#L152), which splits the
expression at its top-level `&&`. A row passes only when every part (a
**conjunct**) is true, so each conjunct can be handled on its own. Conjuncts
are grouped by how many of the block's variables they use
([`FilterPlan`](../src/vortex_rdflib/filters/__init__.py#L131)):

- **No variable:** evaluated once
  ([`evaluate_constant`](../src/vortex_rdflib/filters/__init__.py#L271)). If it is
  false, the block is empty and nothing is matched.
- **One variable:** pushed down to the patterns and `VALUES` tables that bind
  the variable, so rows are dropped before any join.
  - Where the order of the codes settles it (a comparison with a number or a
    date, a test of the language, the datatype, the kind or the IRI), it
    becomes a keep on the match (see [Native predicates](#native-predicates)).
  - Otherwise it is evaluated once per distinct code of the variable — by
    vortex-rdf when it has a native shape, in Python otherwise: over the
    distinct codes of the matched column
    ([`_restrict_pattern`](../src/vortex_rdflib/pushdown/matching.py#L554)), the match
    then compacted to the rows that pass with the native `join_indices` and
    `take` ([`_compact_pattern`](../src/vortex_rdflib/pushdown/matching.py#L601)), or,
    for a probed pattern, over the codes the probes return (in `_probe_join`).
  - A variable that an `OPTIONAL` may leave unbound is not pushed down, nor
    is one that a sub-SELECT projects, as only its solutions tell whether
    they bind it; the conjunct is applied after the join.
    Over rows held in full, one that vortex-rdf decides is still decided
    once per distinct code, before every other conjunct
    ([`_decided_rows`](../src/vortex_rdflib/filters/__init__.py#L532)): BSBM's
    Business Intelligence query 2 drops one product from the rows of a join,
    `?otherProduct != <product>`, and decodes none.
- **Several variables:** applied to the joined rows, with each answer
  remembered per distinct tuple of codes
  ([`tuple_predicate`](../src/vortex_rdflib/filters/__init__.py#L466)). Over columns,
  the test runs while the rows stream out
  ([`_filter_relation`](../src/vortex_rdflib/pushdown/relation.py#L321)), so a `LIMIT`
  above stops it early. Each operand of one variable is computed once per
  code, not once per tuple (see [Operands of one variable](#operands-of-one-variable)),
  and over rows held in full a comparison of two such operands is decided by
  value (see [Comparisons decided by value](#comparisons-decided-by-value)).
- **`EXISTS` / `NOT EXISTS`:** a semi-join or anti-join, see
  [FILTER (NOT) EXISTS](#filter-not-exists).

Pushed-down conjuncts travel in a
[`Pushed`](../src/vortex_rdflib/pushdown/pushed.py#L15), part of the frame a block
is solved under ([`_Frame`](../src/vortex_rdflib/pushdown/blocks.py#L34)). They
reach both sides of a group join and the left side of an `OPTIONAL` or `MINUS`,
but never the right side of an `OPTIONAL` or `MINUS`, where dropping a row
would change the answer. That side takes an `OPTIONAL`'s own condition alone
([OPTIONAL, MINUS and group joins](#optional-minus-and-group-joins)).

During a BGP join, a conjunct over several variables gets three more chances
to act early:

- **Early pruning**
  ([`_prune_early`](../src/vortex_rdflib/pushdown/planner.py#L554)): once the relation
  binds all of the conjunct's variables, the conjunct may be applied mid-join.
  This only happens when a smaller relation would let a later pattern be probed
  instead of matched whole, and it stops as soon as too many rows pass. The
  relation reports a conjunct it was pruned by as applied.
- **Specialization**
  ([`_specialize_tuple_conjuncts`](../src/vortex_rdflib/pushdown/planner.py#L482)):
  when the relation holds a single value for every variable of the conjunct
  but one, the conjunct becomes a test of that one variable
  ([`specialize`](../src/vortex_rdflib/filters/__init__.py#L259)), which
  restricts the pattern binding it as any other does. For example, once
  `?ref` is bound to a single value, `?v < ?ref + 10` is a comparison with a
  number, whose code ranges narrow that pattern's match or its probes; the
  pattern is counted again, and the step planned at the rows that pass. Every
  row the BGP yields then passes the conjunct: its relation reports it applied
  (`Relation.applied`), a join reports what its sides applied, and the FILTER
  does not evaluate it again; the right side of a group join is not handed what
  its left side applied.
- **Equality joins**, below.

### Equality joins

A conjunct `?a = ?b` between the variables of two patterns that share none
would make their join a cross product, every pair then tested by the FILTER.
BSBM BI Q2's inner query is one: the features of one product against every
product's.

```sparql
SELECT ?other (COUNT(*) AS ?shared) WHERE {
  <product> <feature> ?f1 .
  ?other <feature> ?f2 .
  FILTER(?f1 = ?f2)
} GROUP BY ?other
```

When no remaining pattern shares a variable with the relation, the next step
takes the first that such a conjunct links to it, the relation binding `?a`
and the pattern `?b`
([`_equality_link`](../src/vortex_rdflib/pushdown/planner.py#L426)). The step
joins the pattern on `?b` as if the relation bound it to the codes it binds
`?a` to ([`_with_copy`](../src/vortex_rdflib/pushdown/relation.py#L331)): by
probes, a keep-scan or a hash join, as a step on a shared variable does, and
streamed as one when it is the last over the budget. Every row it makes has
`?a` and `?b` the same term, which passes the conjunct, so the relation
reports it applied. The step's trace names the two variables
(`equated_variables`). Where the relation binds `?a` to a single code,
specialization (above) would make the conjunct a test of `?b` alone, but on a
cross product, which matches the pattern whole; the link comes first, so the
step can probe the pattern or narrow its match to the relation's codes.

Equal codes are equal terms, but `=` is the identity of two terms only when
one of them is not a literal: literals compare by value (`"1"` equals
`"01"^^xsd:integer` and `"1.0"^^xsd:decimal`), and a NaN equals nothing, itself
included. So the step joins on the link only where no pair can be two
literals: the relation binds `?a` to no literal (a code in the literals'
range, [`_binds_literal`](../src/vortex_rdflib/pushdown/planner.py#L466)), or
`?b` is a subject or a predicate. A step leaves a bound variable's
restrictions to the pattern that bound it, so the link is not taken either
where the FILTER restricts `?b` alone, a keep at its positions or a deferred
conjunct, such as `?b != <iri>`. Otherwise, as for any other shape
(`STR(?a) = STR(?b)`, `sameTerm`), the step takes the cross product and the
FILTER tests each pair.

### Evaluating in Python

Python evaluates a conjunct once per distinct value (or tuple of values), never
once per row, but for a comparison of two numbers, which compares the two of
every row ([Comparisons decided by value](#comparisons-decided-by-value)).
It has two routes
([`evaluate_column`](../src/vortex_rdflib/filters/__init__.py#L276)):

- **Compiled.** [`compile_fast`](../src/vortex_rdflib/filters/compiler.py#L501)
  compiles the conjunct into a Python function that reads
  the term's spelling ([`parse_spelling`](../src/vortex_rdflib/terms.py#L110))
  instead of building an rdflib term. It covers all of SPARQL 1.1's operators
  and functions but the few listed under [SPARQL semantics](#sparql-semantics),
  the XSD casts and an application's functions. A function of its operands'
  terms is an entry of one table ([`STRICT`](../src/vortex_rdflib/filters/functions.py#L251));
  an unbound operand or an error makes it an error, as §17.2 has it, before it
  is called. A subexpression without a variable is evaluated once, when it is
  compiled. Each conjunct is true or not: an error keeps no row.
- **rdflib's.** rdflib's own evaluator (`_ebv`) on the decoded term
  ([`Conjunct.generic`](../src/vortex_rdflib/filters/__init__.py#L115)), for a
  conjunct the compiler leaves to it. For one of one variable, the values are
  decoded in one `decode_many` call.

Because rdflib's evaluator accepts any expression, the hook takes almost every
`Filter` above a block (see the exceptions below).

`+`, `-`, `*` and `/` follow XPath's numeric type promotion over integers,
decimals, floats and doubles, exactly for integers and decimals; any other
operand but a date, a time or a duration is an error. A quotient of two
integers is a decimal, rounded to 28
digits as rdflib rounds it (XPath leaves the precision open); a decimal divided
by zero is an error, a float or a double divided by zero an infinity, or NaN
(IEEE 754). The specification leaves the lexical form of a result open.
Integers, decimals and doubles are written as rdflib writes them (`1.5 + 4.5`
is `"6.0"^^xsd:decimal`), an infinity and NaN as XML Schema spells them
(`INF`, `NaN`), and a float with the fewest digits that read back as it
([`number_term`](../src/vortex_rdflib/filters/numeric.py#L577)).

The seven XSD casts rdflib's evaluator registers, `xsd:string`, `xsd:float`,
`xsd:double`, `xsd:decimal`, `xsd:integer`, `xsd:boolean` and `xsd:dateTime`
(§17.5), are XPath's casts ([`cast`](../src/vortex_rdflib/filters/values.py#L242)).
That holds while rdflib's own cast (`default_cast`) is the function registered
under the IRI: a function an application registers there instead is called in
its place.

- A simple literal or an `xsd:string` is read in the target's lexical space,
  once XML Schema's whitespace collapse has run: `xsd:integer(" 7 ")` is 7,
  and `xsd:integer("1_0")` is an error.
- A number or a boolean is converted as XPath converts it. `true` is 1, a
  fraction is truncated toward zero to an integer, a float or a double is the
  decimal it holds exactly, and a number is true unless it is zero or NaN. NaN
  and the infinities are no decimal or integer. A date is its midnight as an
  `xsd:dateTime`.
- A cast to `xsd:string` is an IRI's string or a literal's lexical form as the
  data writes it, as `STR` reads it: `xsd:string("01"^^xsd:integer)` is
  `"01"`, where XPath, casting the value 1, writes `"1"`. So a price of a
  datatype SPARQL does not know, such as BSBM's, is a float through
  `xsd:float(xsd:string(?price))`.
- Anything else is an error: an IRI or a blank node cast to anything but
  `xsd:string`, a language-tagged literal, an ill-typed one, a literal of an
  unknown datatype, and one of an XML Schema type SPARQL 1.1's table leaves
  out (`xsd:time`, the `g` types, the durations).

A cast's lexical form is written as a sum's is, except for an
`xsd:dateTime`, which keeps its operand's (rdflib writes Python's `isoformat`,
`+00:00` for `Z`).

A term view keeps the number its lexical form reads as, and the value it
compares as, a date's and a dateTime's among them, once something has read
them (`TermView.operand`,
[`numeric_operand`](../src/vortex_rdflib/filters/numeric.py#L198), and
`TermView.compared`,
[`literal_value`](../src/vortex_rdflib/filters/values.py#L77),
vortex-rdflib#112). A stored literal a conjunct compares on many rows, whose
view is parsed once per code, and the conjunct's own constant, are parsed
once: BSBM BI Q3's date range compares each date twice and parses it once.
A plain numeral, digits with
at most one point, is in every float lexical space, so it is read without
the lexical pattern
([`parsed_number`](../src/vortex_rdflib/filters/numeric.py#L170)). Its double
rounds to the nearest float unless it lies exactly halfway between two
floats, which in the normal float range its low bits tell; there, and
outside that range, the exact value decides
([`nearest_single`](../src/vortex_rdflib/filters/numeric.py#L138),
vortex-rdflib#103).

### Operands of one variable

A conjunct over several variables compiles each of its largest
subexpressions that reads one of them, and no other variable, apart
([`Derived`](../src/vortex_rdflib/filters/compiler.py#L43)). In
`xsd:float(xsd:string(?price)) < ?avgPrice`, BSBM BI Q8's FILTER, that is the
cast of `?price`. A predicate over codes reads the operand's value from the
query's table of that expression's values by code (`QueryTerms.values`,
[`_code_env`](../src/vortex_rdflib/filters/__init__.py#L385)), and computes it
there, from the code's view, the first time a code needs it. The table is
keyed by the expression with its variable abstracted
([`value_key`](../src/vortex_rdflib/filters/exprs.py#L115)), so an aggregate
whose argument is the same expression of another variable fills it too:
Q8's FILTER reads the casts its sub-SELECT's `AVG` computed, one per price.

An operand that casts its variable's string to a type other than
`xsd:string`, `T(xsd:string(?v))` or `T(STR(?v))`, as BSBM BI Q5 and Q8 cast
a price, is computed from the code's spelling instead, without its view
([`spelled_value`](../src/vortex_rdflib/filters/compiler.py#L471)). Its value
depends only on a literal's lexical form, whatever the literal's datatype or
tag, or on an IRI's string: the cast reads that text in the target's lexical
space, as it reads the simple literal `STR` makes
([`spelled_cast`](../src/vortex_rdflib/filters/values.py#L319)), and a blank
node has none, an error. A spelling that escapes a character is read from its
view, which unescapes it. The codes a table lacks are decoded in one batch,
as spellings ([`operand_values`](../src/vortex_rdflib/filters/__init__.py#L444)).

A FILTER comparison over rows held in full and an aggregate's fold read
numbers alone, and those vortex-rdf keeps by term code: its dictionary orders
literals by type and then by value, with the values of each type in a column
of its own, an integer's in `int`, a float's in `float`, and in `number` the
number another datatype's text spells, such as BSBM's prices, which are typed
with a currency. Where an operand is a variable, or a cast of the variable or
of its string to `xsd:float` or `xsd:double`
([`number_read`](../src/vortex_rdflib/filters/compiler.py#L485)), one native
call reads the numbers of a whole column of codes, with no term decoded
([`column_numbers`](../src/vortex_rdflib/filters/columns.py#L90),
`TermDict.values_of_codes`, vortex-rdflib#69). BSBM BI Q8's `AVG` and its
FILTER read up to 181,102 prices this way. An `xsd:float` cast of a string
rounds the doubles of a column to single precision together. The terms the
column does not answer for are read alone, as above: an ill-typed literal, a
special float, an integer past 64 bits, a term of another type, and a number
whose double lies halfway between two floats or below the normal ones, as
rounding twice might miss the nearest float.

Where a variable is read only through such operands, the predicate needs no
view of it once their values are in the tables: those codes are not decoded
([`prime_tuple_views`](../src/vortex_rdflib/filters/__init__.py#L771)). A
predicate over rdflib's terms rather than codes, or one called without the
values, computes each operand in place.

### Comparisons decided by value

A conjunct that is one comparison (`=`, `!=`, `<`, `>`, `<=`, `>=`) of two
operands, each a variable of its own or an operand of one compiled apart, is
recognized when it is compiled
([`compared`](../src/vortex_rdflib/filters/compiler.py#L581)). BSBM BI Q8's
FILTER, `xsd:float(xsd:string(?price)) < ?avgPrice`, is one, over the rows
of a join with the sub-SELECT of averages. Over rows held in full, it
decides the rows a column at a time, before the conjuncts that need a
predicate per row ([`filter_rows`](../src/vortex_rdflib/filters/__init__.py#L501)):
a memoized predicate would cost a call chain per row, every pair of a price
and an average being new.

- Each operand's codes become a column of numbers, and a byte a row with the
  kind of each
  ([`_operand_numbers`](../src/vortex_rdflib/filters/__init__.py#L583)): read
  from the dictionary's value columns where they answer for it, and the
  others from the terms, once per distinct code
  ([`_term_numbers`](../src/vortex_rdflib/filters/__init__.py#L619)): a
  variable's from its term's view, an operand of it from the query's table of
  its values. Nothing else is kept per code: a tuple per code, kept alive,
  set Python's collector walking the query's objects, a third to a half of
  the test's time on BSBM BI Q8.
- A row whose two numbers are of one kind, integers and decimals or floats
  and doubles, is decided by comparing them
  ([`_compared_rows`](../src/vortex_rdflib/filters/__init__.py#L556)); where
  every row's are, as BSBM BI Q8's are, that comparison is all there is, in
  one pass over the two columns with no step per row in Python. Promotion
  within a kind is exact: an integer is the decimal it equals, a float the
  double it equals ([`BINARY_RANKS`](../src/vortex_rdflib/filters/numeric.py#L98)).
  Python then compares the values SPARQL compares after promotion; in both,
  a NaN is less than, equal to and greater than nothing.
- The conjunct's predicate decides every other row: one whose operand is no
  number, an error or unbound, and an integer or a decimal against a float
  or a double, which promotion rounds (as an `xsd:float`, `16777217` is
  `16777216`).

Rows that stream out keep a predicate per row, so a `LIMIT` above still
stops the test early.

### Native predicates

How a single-variable conjunct is decided is settled once, when it is
compiled ([`_compile_conjunct`](../src/vortex_rdflib/filters/__init__.py#L178)),
by the switches. vortex-rdf decides some
([`native_shape`](../src/vortex_rdflib/filters/native.py#L435)): as a **keep**,
which narrows the native match itself, or by **candidate evaluation**, over
the codes the query produced. Neither reads the whole dictionary, and nothing
is remembered between calls.

**Keeps.** Where the codes that pass are a few ranges, or the codes of a few
IRIs, the conjunct narrows the match of every pattern that binds its variable
([`as_keep`](../src/vortex_rdflib/filters/native.py#L533),
[`native_restriction`](../src/vortex_rdflib/filters/native.py#L547)), and the
rows that fail never leave vortex-rdf:

| Conjunct | What the match keeps |
| --- | --- |
| one that reads its variable's kind alone: `isIRI(?v)`, `isIRI(?v) \|\| isBlank(?v)`, `!isLiteral(?v)` | the ranges of the kinds it is true for; it is evaluated once per kind |
| `?v = <iri>`, `<iri> = ?v`, `sameTerm(?v, <iri>)`, `?v IN (<iri>, ...)` | the IRIs' codes, from one `encode_many`; an IRI the dictionary lacks has none |
| `?v` compared with a number, an `xsd:date` or an `xsd:dateTime` by `<`, `<=`, `>`, `>=` or `=` | the range of the values that pass, in each numeric datatype, or with and without a timezone |
| `datatype(?v) = <iri>`, `lang(?v) = "tag"`, `langMatches(lang(?v), "range")` | the ranges of the datatype or of the languages |
| `strstarts(str(?v), "prefix")` | the range of the IRIs that start with it; literals and blank nodes are left undecided |

- One `TermDict.filter_ranges_all` call gives the ranges for all the
  comparisons, tests and prefixes of a variable. It searches the dictionary's
  order and reads no candidate, in a few microseconds. BSBM BI Q3 takes four
  weeks of reviews, `?date >= "2008-04-26"^^xsd:date && ?date <
  "2008-05-24"^^xsd:date`: 28 codes, and a match of 72,261 dates, not of all
  315,148.
- vortex-rdf leaves some codes undecided, such as an integer past 64 bits. The
  keep admits those too, and the conjuncts are then evaluated over the codes
  the match brings, as candidates. Where the keep admits no undecided code, as
  is usual, nothing is left to evaluate.
- The ranges are cut to the terms that can stand at the variable's positions: a
  predicate is an IRI, and only an object can be a literal. A condition every
  such term meets, such as `isIRI(?p)`, is settled without a keep.
- A variable's keeps are intersected per position
  ([`intersect`](../src/vortex_rdflib/keeps.py#L45)). A pattern left with no
  code matches nothing, and nothing is counted or matched for it: IRIs the
  dictionary lacks, `IN ()`, a range that holds no term.
- A `LIMIT`, an `ASK` or a `COUNT` over one pattern stops or counts the
  narrowed match where its conditions leave nothing to evaluate. A probe
  carries the ranges into vortex-rdf and tests a code set on the rows it gets
  back.

**IRI inequality.** `?v != <iri>`, `<iri> != ?v` and `?v NOT IN (<iri>, ...)`
are true for every term but those IRIs, literals included (`RDFterm-equal`
is an error only between two literals). They are decided over the candidate
codes: every one passes but the IRIs' own codes, looked up as a keep's are,
with nothing decoded and no other call
([`IriNotIn`](../src/vortex_rdflib/filters/native.py#L174)). An IRI the
dictionary lacks excludes no code. This is no keep: it would admit all codes
but a few, and cost each probe more than the rows it drops.

**Candidate evaluation.** These are decided over candidate codes:

- `REGEX`, `CONTAINS`, `STRSTARTS` and `STRENDS` with the text `?v` or
  `STR(?v)`, optionally under `LCASE` or `UCASE`;
- `?v` compared with a number, a date or a dateTime by `!=`;
- the conjuncts of the table that leave a code undecided, and those over rows
  (a variable an `OPTIONAL` may leave unbound).

The candidates are the codes the variable first has: the distinct codes of
its matched column, of the join step that binds it, or of the rows the
probes reached. They go to `TermDict.filter_codes(kind, arg, codes)`, which
answers each code passed, failed or undecided
([`evaluate`](../src/vortex_rdflib/filters/native.py#L232)). The undecided codes
go on to the Python routes.

Only the codes in a predicate's domain are sent:

- the literal predicates fail every IRI and blank node, and `!=` passes them
  all;
- the string functions fail them too, unless the text is `STR(?v)`: then IRIs
  are sent, and blank nodes, whose `STR` is their label, stay with the Python
  routes.

A code that is no term's, such as the empty graph name or the negative code of
a constant outside the dictionary, is left undecided under every shape.

A variable's predicates that read the same codes are one
`TermDict.filter_codes_all` call
([`AllOf`](../src/vortex_rdflib/filters/native.py#L106)): all its literal
predicates but `!=`, all its `!=` comparisons, and all its `STR(?v)` texts,
two or more of a kind. Two searches of one text, `CONTAINS(?label, "a") &&
CONTAINS(?label, "b")`, then read its candidates once, where a call per search
reads them twice. A code passes when every predicate passes it, fails when
one fails it, and is undecided otherwise; an undecided code goes through
every predicate's Python routes, so the answer is the one a call per
predicate gives. A predicate vortex-rdf refuses (`TermPredicate` raises the
`ValueError` `filter_codes` would) is a call of its own.

Where vortex-rdf could answer otherwise than the specification, the codes go
to the Python routes:

- `langMatches` is only native for `*` and for ranges made of ASCII letters
  and digits, given as a simple literal.
- vortex-rdf compares numbers as SPARQL 1.1 does (XPath's promotion, an
  `xsd:float` at single precision, an ordering of a literal without a numeric
  value an error), and leaves undecided the values an engine may decide
  otherwise: the special floats, integers past 64 bits or outside their type's
  range, decimals past 18 fractional digits, and an integer from 2^53 or a
  decimal of more than 15 significant digits against a float or a double.
- It compares dates, and dateTimes, in XML Schema's partial order: two with a
  timezone by their instants, two without by their local time. One of each is
  left undecided, and so is a value outside its columns' range or with a
  fraction past microseconds.
- A typed constant outside its datatype's range, such as `"300"^^xsd:byte`, is
  never decided natively. `xsd:long` and `xsd:unsignedLong` values beyond 64
  bits come back undecided.
- A string constant whose language tag is not lower-case stays with the
  Python routes, because vortex-rdf compares a constant's tag as written and
  SPARQL compares tags case-insensitively (the dictionary stores them
  lower-cased). So does a `STR(?v)` text with a language-tagged constant.
- `REGEX` is native only for patterns Python itself compiles. vortex-rdf
  decides a pattern only when it is in its allow-list grammar. It leaves
  Unicode-sensitive constructs (`\w`, `\b`, flag `i`, ...) undecided on
  non-ASCII text, and `$` without flag `m` undecided on text ending in a
  newline. Only flags `i`, `s` and `m` are passed; `x` and `q`, which change
  how the pattern reads, leave the conjunct to the Python routes.
- `LCASE` and `UCASE` are decided on ASCII text only.

### Visibility and fallbacks

As in rdflib's `evalFilter`, a filter sees the block's variables, the outer
bindings named in the node's `_vars` or in the query's `initBindings`, and all
outer bindings when it sits directly inside an `EXISTS` body (see
`analyze_filter`).

**Left to rdflib:**

- a `FILTER` that uses an impure function (`RAND`, `UUID`, `STRUUID`,
  `BNODE()`), since remembering its result per value would change the answer;
- a conjunct that, in rdflib, could see a variable an enclosing join binds row
  by row; the hook solves both sides separately, so the conjunct could not see
  it ([`_reject_env_references`](../src/vortex_rdflib/pushdown/blocks.py#L543));
- a conjunct on a variable both the block and such a row bind, where rdflib's
  filter forgets the row's binding (a `VALUES` table's, outside the node's
  `_vars`, or any in a group of an `EXISTS` body), so sees it unbound;
- a conjunct holding an `EXISTS` that names an outer binding the filter does
  not see (an `OPTIONAL`'s filter sees only the query's `initBindings`), where
  rdflib evaluates the filter once per row and calls the hook with the row
  bound: the `EXISTS` would see the binding
  ([`_reject_forgotten_exists`](../src/vortex_rdflib/pushdown/blocks.py#L571)).

## Projection, LIMIT/OFFSET and ASK

**Shape:** `Slice(Project(block))`, `Project(block)`, `AskQuery(Project(block))`.

```sparql
SELECT ?s WHERE { ?s <p> ?o } LIMIT 10
ASK { ?s <p> "42" }
```

- **Projection** decodes only the projected variables (in `_yield_rows`).
- **`LIMIT`/`OFFSET`** is applied to the code rows, before anything is
  decoded. Without `ORDER BY` or `DISTINCT`, `_eval_head` also passes the limit
  down to the block. A block that is a single pattern then calls
  `match_codes(..., limit=k)`, and the scan stops after k rows. This needs
  nothing to be left for Python to filter out
  ([`_limit_reaches_match`](../src/vortex_rdflib/pushdown/matching.py#L353)). The
  limited match then returns the first rows of the full match, in its order: a
  secondary index's order for a pattern a by-copy index serves, else base order.
  A pattern that repeats a variable is read a chunk at a time until k of its
  rows agree.
- **`ASK`** ([`_block_nonempty`](../src/vortex_rdflib/pushdown/head.py#L300)) over
  a single pattern, whose `FILTER` (if any) is made of keeps only (see
  [Native predicates](#native-predicates)), is `count_quads(..., limit=1)`: it
  stops at the first match, without matching rows or decoding terms. Any other
  `ASK` solves its block with a one-row limit and checks for a first row.

## DISTINCT

**Shape:** `Distinct(Project(block))`, possibly under `Slice` and above
`OrderBy`.

```sparql
SELECT DISTINCT ?p WHERE { ?s ?p ?o }
```

[`_eval_distinct`](../src/vortex_rdflib/pushdown/head.py#L260) drops the
duplicate tuples of codes
([`_code_distinct`](../src/vortex_rdflib/pushdown/head.py#L270)) and decodes
what is left: one code is one term, so no term is read to compare it. For a
single column this is the native `U64Column.distinct`, which keeps the
first-seen order. `LIMIT` applies to what is left, lazily.

The head reads every row of its block, so below a `DISTINCT` a sub-SELECT
alone, or a `UNION`, is a block, as below an `ORDER BY` ([ORDER BY](#order-by)).

**Left to rdflib:** `REDUCED`.

## Aggregates and GROUP BY

**Shape:** `AggregateJoin(Group(block))` with `COUNT(*)`, `COUNT(?v)` or
`COUNT(DISTINCT ?v)`, the `SAMPLE` that rdflib adds for each `GROUP BY`
variable, and `SUM`, `AVG`, `MIN`, `MAX` and `SAMPLE` of a variable or of an
expression of one variable ([below](#sum-avg-min-max-and-sample)). The
`Extend` nodes above it that name the results are the hook's too
([Renames](#renames)), and so is a `HAVING`, decided over the codes of the
results it reads before any solution is made ([HAVING](#having)), as in a
sub-SELECT, which keeps the aggregate's codes
([Sub-SELECT of an aggregate](#sub-selects-and-joins-over-solutions)).

```sparql
SELECT ?p (COUNT(*) AS ?n) WHERE { ?s ?p ?o } GROUP BY ?p
```

[`_eval_aggregate`](../src/vortex_rdflib/pushdown/aggregate.py#L24) has four paths:

- **One pattern, no `GROUP BY`, COUNTs only:** a `COUNT(*)` or `COUNT(?v)`
  is a single `count_quads` call
  ([`_exact_count`](../src/vortex_rdflib/pushdown/matching.py#L204)), and no
  row is matched. This also works under a `FILTER` made of keeps only:
  the count uses them.
- **A last join the aggregate does not read:** when no COUNT is `DISTINCT`
  and nothing is folded, the block is solved knowing which variables are
  read: the group keys and the variables the COUNTs name. A join whose last
  pattern binds none of them weighs each row it joins by the rows it would
  make, instead of making them. A probe per row becomes an uncapped count
  ([`_probe_counts`](../src/vortex_rdflib/pushdown/probes.py#L54)), with the
  pattern's code ranges narrowing it as they narrow a match; a side matched
  whole is tallied by the one variable it shares (`value_counts`,
  [`_key_weights`](../src/vortex_rdflib/pushdown/blocks.py#L1063)). The
  aggregate adds the weights. The join is a lazy group join's one-pattern
  side ([`_join_side`](../src/vortex_rdflib/pushdown/blocks.py#L1014)) or a
  BGP's last probe step
  ([`_probe_count_step`](../src/vortex_rdflib/pushdown/planner.py#L747)),
  under `GRAPH` and under a `FILTER` that leaves nothing to test on the rows.
  The probes step aside where only the rows tell: a new variable at two
  positions, a code-column keep or a deferred restriction on one, and the
  union default graph of a store where some triple is in several graphs,
  whose rows are made a set.

  ```sparql
  SELECT ?o (COUNT(*) AS ?n) WHERE { VALUES ?o { <a> <b> } ?s <p> ?o } GROUP BY ?o
  ```

- **A cross product:** when the block joins two sides that share no
  variable, one binding every group key and the other every variable an
  aggregate folds, each row of the first side folds the other side into its
  group, and the pairs are never made ([below](#cross-products)).
- **Otherwise** the block is solved, and its rows are grouped and counted as
  native columns of codes, whatever body it has: a join's columns as they
  are, rows as columns made of them, a streamed join's pieces as they come
  ([`_aggregate_rows`](../src/vortex_rdflib/pushdown/grouping.py#L69),
  [`_column_batches`](../src/vortex_rdflib/pushdown/relation.py#L691),
  vortex-rdflib#69). No row is read in Python
  ([`Partition`](../src/vortex_rdflib/pushdown/partition.py#L17)):
  `group_ids` over the key columns numbers each row's group, in the order
  the keys are first seen, and `fold_by_group` counts each group's rows, and
  those that bind a variable. `COUNT(DISTINCT ?v)` takes the first row of
  each group and code of `?v`, by `group_ids` again, and counts those. An
  unbound value is a code of its own in such a column, and so is a term the
  dictionary lacks ([`code_column`](../src/vortex_rdflib/code_columns.py#L25)).
  Where nothing adds up every row, a streamed join is not held: once its rows
  pass [`SETTINGS.held_rows`](../src/vortex_rdflib/settings.py#L236), those that
  hold the same codes are made one, which stands for them all
  ([`held_rows`](../src/vortex_rdflib/pushdown/partition.py#L89)).

Only the group keys are decoded.

A `GROUP BY` makes a group per key its rows have, so over no rows it has no
solution (§18.5.1). rdflib's evaluator makes one that binds nothing, and that
joins every row beside a sub-SELECT (vortex-rdflib#122): BSBM's Business
Intelligence query 2 listed ten products as similar to one the data does not
hold. Without a `GROUP BY` there is always one group, and over no rows its
`COUNT`, `SUM` and `AVG` are `0`.

### SUM, AVG, MIN, MAX and SAMPLE

The other aggregates are folded over each group's codes
([`_Fold`](../src/vortex_rdflib/pushdown/folding.py#L29)). The argument is
a variable, or an expression of one variable
([`compile_value`](../src/vortex_rdflib/filters/compiler.py#L529)).
The block is solved and grouped as for `COUNT`.

vortex-rdf folds the numbers its dictionary keeps by code
([`_fold_numbers`](../src/vortex_rdflib/pushdown/folding.py#L142),
vortex-rdflib#69). One native call reads the argument's numbers for the whole
column of codes ([Operands of one variable](#operands-of-one-variable)),
another gives each group's sum, least or greatest
([`Numbers.fold`](../src/vortex_rdflib/filters/columns.py#L83),
`fold_by_group`), and no term is decoded but the one a `MIN` or a `MAX`
answers. On BSBM BI Q5 and Q8 this cut the time spent in aggregates to less
than a tenth. The terms are still read, in Python, for a group of which one row holds no such
number, such as an ill-typed literal, a special float or a term of another
type, or whose integers add up past 64 bits; for a sum of decimals, which is
written with as many digits as its operands are; and for a sum of the
`DISTINCT` results of an expression, which the codes do not tell apart.
`SAMPLE` is the first bound code of each group
([`first_bound`](../src/vortex_rdflib/pushdown/partition.py#L55)).

Over terms, the argument is evaluated once per distinct code, the codes
decoded in one batch
([`_arguments`](../src/vortex_rdflib/pushdown/folding.py#L223)): a
variable's value is its term, and an expression's goes in the query's table of
that expression, which a FILTER operand of the same expression reads. A cast
of the variable's string is read from the codes' spellings, without their
views, as there.

Either way each group is folded in row order, as SPARQL 1.1 defines its set
function (§18.5.1), so a value that is an error leaves the aggregate unbound:

- `SUM` adds the values with `op:numeric-add`, from `0`
  ([`numeric_sum`](../src/vortex_rdflib/filters/numeric.py#L346)). The sum
  has the widest type among them (integer, decimal, float, double); integers
  and decimals are added exactly, floats at single precision. A value that
  is not a number, or an error, makes the sum an error. An unbound variable
  is an error (§18.5).
- `AVG` divides that sum by the count of values
  ([`numeric_average`](../src/vortex_rdflib/filters/numeric.py#L510)). An
  integer or decimal sum gives a decimal, to 28 digits as rdflib divides; a
  float sum gives a float. Over no value that is not an error, the average is
  `0`.
- `MIN` and `MAX` give the first and the last value in the order `ORDER BY`
  sorts by ([The order of terms](#the-order-of-terms)), the first in row order
  among equal ones, as §18.5.1.5 and §18.5.1.6 define them
  ([`_chooser`](../src/vortex_rdflib/pushdown/folding.py#L290)). A group of
  numbers compares them; any other group ranks its distinct terms. A
  variable's unbound rows are skipped, as rdflib skips them. Where an
  expression is an error on a row of the group (`xsd:integer("x")`, or its
  variable unbound), the aggregate is an error, so unbound, as Oxigraph has
  it.
- `SAMPLE` of a variable is its first bound value.
- `DISTINCT` drops the values whose term an earlier value repeats: a
  variable's by its code, an expression's by the term it evaluates to.

BSBM's Business Intelligence query 8 averages each product's offer prices:

```sparql
SELECT ?product (AVG(xsd:float(xsd:string(?price))) AS ?avg)
WHERE { ?offer bsbm:product ?product ; bsbm:price ?price }
GROUP BY ?product
```

A group folds its rows in the order the block gives them; the order of a
group's values is the implementation's (§18.5).

A group's value is a term view: a sum or an average keeps its number, and its
rdflib literal is made only for a solution rdflib receives
(vortex-rdflib#111). Its code is the one its spelling has
([`_view_codes`](../src/vortex_rdflib/pushdown/blocks.py#L219)): the
dictionary's, where it holds that term, looked up in one
batch, and otherwise the query's own, which a constant of the query has too
where it is the same term
([`ForeignTerms`](../src/vortex_rdflib/query_scope.py#L36)). A `FILTER`, a
`HAVING` and a join over a sub-SELECT's solutions read the number from the
code's view, without parsing it: BSBM BI Q8's FILTER
reads each product's average as the `AVG` computed it. The solutions rdflib
receives get their literals in one pass over the groups, before rdflib reads
any of them
([`solutions`](../src/vortex_rdflib/pushdown/answers.py#L67)): made one per
solution, between rdflib's steps over it, they cost BSBM BI Q6 3 ms more.

Where rdflib and the specification part ways:

| Aggregate | rdflib | SPARQL 1.1, and the hook |
|---|---|---|
| `SUM` over a value that is not a number: a string, an IRI, an ill-typed literal (`"abc"^^xsd:integer`) | the query raises | an error, so unbound |
| `AVG` over a value that is not a number | the value is skipped | an error, so unbound |
| `AVG` over values none of which is a number (`"a"`, `"b"`) | `0` | an error, so unbound |
| `SUM`, `AVG` over a row that leaves the variable unbound | the row is skipped | an error, so unbound (as Oxigraph has it); an `AVG` with no other value is `0` |
| `MIN`, `MAX` of an expression that is an error on a row of the group (`xsd:integer("x")`, its variable unbound) | the query raises `TypeError`; over the error alone, its message as a string | an error, so unbound (as Oxigraph has it) |
| `AVG` of floats | an `xsd:double` | an `xsd:float` |
| `SUM`, `AVG` of `xsd:float` values | added at double precision: three `"0.1"^^xsd:float` sum to `"0.30000000000000004"` | at single precision: `"0.3"` |
| `SUM` of a single value of a type derived from `xsd:integer` (`"7"^^xsd:byte`) | that type | `xsd:integer` (`op:numeric-add(7, 0)`) |
| a sum or an average that is infinite or NaN | `"inf"`, `"nan"`, which no XML Schema number spells | `"INF"`, `"NaN"` |
| an argument that is an expression | rdflib's evaluator | the table under [SPARQL semantics](#sparql-semantics) applies |
| any, with a `GROUP BY`, over no rows | one solution, which binds nothing | no group, so no solution |

[`tests/pushdown/test_pushdown_aggregates.py`](../tests/pushdown/test_pushdown_aggregates.py)
checks each row, and compares the numeric folds with Oxigraph's.

**Left to rdflib:** `GROUP_CONCAT`, `SAMPLE` of an expression, an aggregate
of an expression of no variable or of several, of one that is rdflib's to
evaluate ([SPARQL semantics](#sparql-semantics)), of a
variable the context binds, `GROUP BY` on an expression, and `COUNT` of an
expression. With a `GROUP BY`, rdflib's aggregates fold groups the hook makes
of the rows rdflib gives the pattern
([`_grouped`](../src/vortex_rdflib/pushdown/aggregate.py#L40)), so there too no
rows have no group; the query trace records it as a `groups_over_rdflib_rows`
event naming the node below the `GROUP BY` (`algebra_node`).

### Cross products

BSBM's Business Intelligence query 4 averages, for each feature of a product
type, the prices of the offers whose product lacks it:

```sparql
SELECT ?feature (AVG(xsd:float(xsd:string(?price))) AS ?avg) WHERE {
  { SELECT DISTINCT ?feature { ?p a ?type ; bsbm:productFeature ?feature } }
  ?product a ?type .
  ?offer bsbm:product ?product ; bsbm:price ?price .
  FILTER NOT EXISTS { ?product bsbm:productFeature ?feature }
}
GROUP BY ?feature
```

The features and the offers share no variable, so the body is their cross
product: for the largest type, 1,309 features by 22,511 offers, 29.5 million
pairs to make and filter. Instead,
[`_product_fold`](../src/vortex_rdflib/pushdown/product_folds.py#L18) folds each
feature over the offers
([`products`](../src/vortex_rdflib/pushdown/products.py)):

- The **value side** binds every variable a fold reads, and the **key
  side** is the other one. Each side may bind group keys, or neither, and a
  `COUNT` may name either side. The sides are a group join's two sides, or
  the patterns of a BGP that reach a folded variable through shared
  variables, and the other patterns. Without folds, the key side is the
  one that binds the first group key, or the left one: the first pattern's
  part of a BGP. Each side is solved apart, as the block solver would solve
  it.
- A `FILTER` over the product keeps a pair where each of its conjuncts is
  true, and each conjunct is solved once:
  - A `NOT EXISTS` or `EXISTS` conjunct is solved as
    [FILTER (NOT) EXISTS](#filter-not-exists) solves it. One whose body
    shares variables with both sides is solved into the pairs of keys it
    matches: the codes of the variables it shares with each side. A key
    row then skips (`NOT EXISTS`) or keeps alone (`EXISTS`) the value rows
    whose keys are paired with its own. The fold looks up no other pair,
    so a body of one pattern is read for one side's codes alone: those of
    the side that binds fewer distinct codes of the variables it shares,
    the value side where both bind as many. It is planned as a lazy join's
    one-pattern side is for its left rows
    ([`_plan_side`](../src/vortex_rdflib/pushdown/blocks.py#L952)): probed
    by those codes where the pattern holds far more rows, keep-scanned
    where each probe would scan, matched whole otherwise. BI Q4's body is
    probed by the offers' products, and reads 750 to 24,771 of the store's
    212,342 feature pairs (vortex-rdflib#84). A body of several patterns is
    solved whole. A body `FILTER` that equates a
    variable of the body with a side's is read as that variable shared,
    where it answers alike (see
    [An equality with the block](#filter-not-exists)). One that names one
    side's variables alone filters that side first.
  - Any other conjunct that names one side's variables alone filters that
    side, as a `FILTER` over it, so the block solver tests it in that
    side's scans, as it would on the made product. Its value is the same in
    every pair that side's row is in. One that names neither side's
    variables, such as a constant, filters the key side. BI Q4 with a
    delivery filter on the offers (`?days <= 3`) is folded this way.
- The value side's group keys split its rows into value groups; without
  such keys there is one, of every value row. A group is the key rows of
  one key-side key, each with the rows it keeps of one value group. Without
  `GROUP BY` there is one group. A key row that keeps no row makes none.
- A group's rows are its key rows' pairs with the value rows each one
  keeps, in key-row order, and each key row's in value-row order: the order
  the made product's rows would fold in. `COUNT(*)` counts them,
  `COUNT(?v)` counts those that bind `?v`, and the folds fold the value
  rows' codes as above. `DISTINCT` takes each term once: a
  `COUNT(DISTINCT ?v)` of a value-side variable counts every term of the
  value group but those whose rows a key row's `NOT EXISTS` all skips.
- A sum of integers or decimals of one type is exact, so it is the value
  group's total less the values of the rows a `NOT EXISTS` skips, or the
  values of the rows an `EXISTS` keeps
  ([`ExactSums`](../src/vortex_rdflib/filters/numeric.py#L432)): the work is
  the value rows and the matched pairs, not every pair. A decimal is written
  as a sum in order writes it: `1.10` plus `2.5` is `3.60`, where the total
  `3.601` less `0.001` is `3.600`. Values of several types, errors and
  non-numbers go through the same fold as a group's codes.

Float and double sums keep their order: they are added at single (double)
precision, one addition after another, each key row's kept values in turn.
One native call (`vortex_rdf.sum_selections`) makes the sums of every group
of one key row, each group a selection of the value rows: all but those its
`NOT EXISTS` skips, or those its `EXISTS` keeps
([`selected_sums`](../src/vortex_rdflib/filters/numeric.py#L402)). In BI Q4 a
group is a feature, so 1,308 sums over 21,781 prices, 28 million additions,
take 34 ms instead of 1,470 ms (vortex-rdflib#69). The sum of a group of
several key rows runs on from one to the next, and stays in Python
([`uniform_sum`](../src/vortex_rdflib/filters/numeric.py#L363)). The query
trace records each fold as a `product_fold_complete`
event, with the rows of both sides, the pairs the spanning conjunct
matched among the codes it was read for, the groups and the rows folded.
A body of one pattern is traced as a lazy join's side, as a
`join_plan_complete` event whose input rows are the codes it was read for.

The block solver makes the product where the fold would answer differently,
or might:

- a `COUNT(DISTINCT *)`, whose distinct rows are distinct pairs;
- folded variables on both sides;
- a `FILTER` conjunct that names both sides' variables, such as
  `?price < ?limit`, which is decided per pair; one that holds an `EXISTS`
  under another operator (`?v > 4 || EXISTS { … }`), which rdflib's
  evaluator decides seeing the whole row; one that draws anew on each call,
  such as `RAND()`, which the made product draws once per pair;
- two `NOT EXISTS` or `EXISTS` conjuncts that each span both sides;
- a conjunct whose body shares a variable that a side or the body's
  solutions may leave unbound;
- a conjunct whose body sees a row's binding through a `FILTER` of its own,
  other than an equality read as a shared variable, which no pair of keys
  stands for.

### Renames

rdflib names an aggregate's results with one `Extend` per projected
variable: its `AggregateJoin` binds `__agg_1__`, `__agg_2__`, …, and each
`Extend` copies one of them into its name.

```sparql
SELECT ?g (COUNT(?s) AS ?n) WHERE { ?s <group> ?g } GROUP BY ?g
```

```text
Project(?g ?n)
└─ Extend(?n := __agg_1__)
   └─ Extend(?g := __agg_2__)
      └─ AggregateJoin
```

rdflib's `evalExtend` copies the whole solution twice per step, `forget`
then `merge`, through `FrozenBindings`' `Mapping` methods, which type-check
every key. [`_eval_renames`](../src/vortex_rdflib/pushdown/renames.py#L68)
takes the chain from the top `Extend` down, as long as each expression is a
variable in its `Extend`'s `_vars`, the variables its pattern may bind
([`_chain`](../src/vortex_rdflib/pushdown/renames.py#L79)). It copies each
solution of the node below once, with every rename applied in rdflib's order
([`_renamed`](../src/vortex_rdflib/pushdown/renames.py#L106)). The node below
goes through rdflib's `evalPart`, which offers it to the hook again: the
aggregate is still the hook's, or rdflib's where the hook leaves it to
rdflib.

The copy is the one rdflib's steps make. With the source in `_vars`,
`forget` keeps it, so each step:

- binds the target to the source's binding in the solution, including the
  `None` rdflib carries for a group key that no row binds;
- else binds it to the source's value in the query's `initBindings`, where
  `FrozenBindings` looks next;
- else leaves the solution as it is.

The copy keeps every variable, the `__agg_n__` ones too: an `ORDER BY` on an
aggregate reads them above the renames. A `BIND(?x AS ?y)` whose pattern
binds `?x` is a chain of one rename.

A computed value is a step of the chain too: an `Extend` with any other
expression ([`plan`](../src/vortex_rdflib/pushdown/computed.py#L48)), such
as `(SUM(?x) / COUNT(?x) AS ?mean)` over an aggregate or `BIND(UCASE(?name) AS
?key)`. It is evaluated on the value layer, as a FILTER is
([SPARQL semantics](#sparql-semantics)): `xsd:float(?a) / ?b` is a float, where
rdflib's evaluator makes it a decimal. Each variable is read from the solution
as the step before leaves it, where rdflib's `forget` keeps it, and from
`initBindings` otherwise; the value is bound, or the solution left as it is
where it errs. A value is worked out once per distinct tuple of the terms it
reads, from a bounded memo, unless the expression calls an application's
function, which is called for each solution. The expression is compiled once per
query (`QueryScope.plans`), although rdflib offers its `Extend` again for
each row of a pattern it evaluates per row, as it does a `FILTER EXISTS`
body.

An `Extend` whose expression is rdflib's to evaluate ends the chain, and so does
a variable its pattern does not bind, which `forget` may drop. rdflib evaluates
that `Extend`, and offers the hook the node below it again.

The renamed solutions are `_Solution`s, so rdflib's `Project` copies each one
once more straight from its dict. The trace reports each chain as
`renames_complete`: how many renames and computed values it applied, and to
how many solutions.
Each sub-SELECT of BSBM's Business Intelligence queries 3, 5 and 7 is such a
chain over thousands of groups.

### HAVING

rdflib solves a query's `HAVING` as a `Filter` over the renames of its
`GROUP BY` keys and its `AggregateJoin`, and reads each variable it names
through an aggregate of its own: an aggregate the `SELECT` names too is
named twice, and a group key, like any other variable, is read as a
`SAMPLE` of it, in a `HAVING` of no aggregate too. BSBM's Business
Intelligence query 6 keeps the reviewers whose average score for a
producer's products is half as high again as the average of all of those
products' scores ([below](#union)):

```sparql
SELECT ?reviewer (AVG(xsd:float(?score)) AS ?reviewerAvgScore) WHERE { … }
GROUP BY ?reviewer
HAVING (AVG(xsd:float(?score)) > MIN(?avgScore) * 1.5)
```

Where the hook answers the aggregate, it decides the `HAVING` before any
solution is made, as it decides a sub-SELECT's
([Sub-SELECT of an aggregate](#sub-selects-and-joins-over-solutions)), and
makes the solutions of the groups it keeps alone
([`_having`](../src/vortex_rdflib/pushdown/solution_filters.py#L64)):

- The aggregate is answered once, and only the results the `HAVING` reads
  are coded ([`codes`](../src/vortex_rdflib/pushdown/answers.py#L45)): a sum or an
  average by its number's spelling, without its literal (see
  [SUM, AVG, MIN, MAX and SAMPLE](#sum-avg-min-max-and-sample)).
- The `HAVING` keeps the groups every conjunct holds for, decided as a
  [FILTER](#filter) over rows of codes is
  ([`_having_picks`](../src/vortex_rdflib/pushdown/subselect.py#L279)).
- The kept groups' solutions are made and renamed
  ([`picked`](../src/vortex_rdflib/pushdown/answers.py#L36),
  [`solutions`](../src/vortex_rdflib/pushdown/answers.py#L67), and
  [Renames](#renames)): a sum's or an average's literal is made for those
  groups alone, and equal numbers share one.
- An aggregate equal to one before it, the same function, `DISTINCT` or
  not, of the same variable or of an expression with the same
  [`value_key`](../src/vortex_rdflib/filters/exprs.py#L115), is folded once,
  and binds that one's term
  ([`_answer`](../src/vortex_rdflib/pushdown/aggregate.py#L54)): Q6's average, in its
  `SELECT` and its `HAVING`, or a `SUM` written twice. Equal `COUNT`s are
  each counted.

The query trace records it as a `having_over_codes` event: the groups, the
groups kept, the results read, and the time it took to code and decide them.
On Q6 at 10K products, one instance's 1,023 reviewers' averages are coded
and decided in 3.7 ms, and the 84 it keeps, whose averages take 10 values,
get 10 literals rather than 2,046; Q6's 40 instances take 2.0 s rather than
2.5 s.

The `HAVING` stays the [FILTER](#filter) over rdflib's solutions where the
hook leaves the aggregate to rdflib (a `GROUP_CONCAT`, or a `SAMPLE` of a
variable the `initBindings` bind, which rdflib makes of any such variable a
`HAVING` names), or its renames (a switch); where the FILTER route leaves the
expression to rdflib (an impure one such as `RAND()`; rdflib evaluates no
`EXISTS` in a `HAVING`); in a context that binds more than the
`initBindings`, which rdflib's `HAVING` does not read; and where a result's
code would not be the term rdflib carries.

### UNION

BSBM's Business Intelligence query 6 averages the scores each reviewer gave
a producer's products, where a review holds up to four ratings:

```sparql
SELECT ?reviewer (AVG(xsd:float(?score)) AS ?reviewerAvgScore) {
  { SELECT (AVG(xsd:float(?score)) AS ?avgScore) {
      ?product bsbm:producer %Producer% .
      ?review bsbm:reviewFor ?product .
      { ?review bsbm:rating1 ?score } UNION { ?review bsbm:rating2 ?score } UNION
      { ?review bsbm:rating3 ?score } UNION { ?review bsbm:rating4 ?score } } }
  ?product bsbm:producer %Producer% .
  ?review bsbm:reviewFor ?product ; rev:reviewer ?reviewer .
  { ?review bsbm:rating1 ?score } UNION { ?review bsbm:rating2 ?score } UNION
  { ?review bsbm:rating3 ?score } UNION { ?review bsbm:rating4 ?score }
}
GROUP BY ?reviewer
HAVING (AVG(xsd:float(?score)) > MIN(?avgScore) * 1.5)
```

An aggregate reads every row of its group, and so does a head with an
`ORDER BY` or a `DISTINCT` ([ORDER BY](#order-by)), so below either a `UNION`
is a block ([`Union`](../src/vortex_rdflib/pushdown/algebra.py#L186)). Both
aggregates of the query are the hook's:

- Each branch is solved on its own, and its rows follow those of the branch
  before, as rdflib's `evalUnion` gives them
  ([`_solve_union`](../src/vortex_rdflib/pushdown/blocks.py#L706)). rdflib
  nests `{A} UNION {B} UNION {C}` as `Union(Union(A, B), C)`; the block reads
  the three branches in a row. A variable some branch does not bind is
  unbound in that branch's rows, and a join on it is compatible with every
  row of the other side ([group join](#optional-minus-and-group-joins)). A
  branch is any block, or a sub-SELECT as the table of its solutions.
- A join whose right side is a `UNION` joins the left rows with each branch
  in turn, as SPARQL's join distributes over a union. A branch of one pattern
  is planned as a lazy join's side is ([`_plan_side`](../src/vortex_rdflib/pushdown/blocks.py#L952)),
  whatever the join: probed by the left rows' keys where the pattern holds
  far more rows, matched whole otherwise, as the joins over rdflib's rows
  narrow a `UNION`
  ([Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)).
  The trace records a `join_plan_complete` event per branch.
- A `FILTER` above the `UNION` hands each branch its conjuncts on the
  variables every branch binds; those on the others are tested on the rows,
  and so is a conjunct one branch applies and another does not, such as an
  equality one branch joins on ([Equality joins](#equality-joins)).
- Under `GRAPH ?g`, a branch without the graph's column, such as a `VALUES`
  table, is the same in every graph, and one with it is not: such a `UNION`
  is left to rdflib.

Elsewhere a `UNION` stays rdflib's, and the joins over solutions narrow it:
under a `LIMIT` they read a lazy join's left side a batch at a time, where a
block would solve it whole. The trace reports each `UNION` solved as a block
as a `block_operator_complete` event, with the operator `Union`.

## OPTIONAL, MINUS and group joins

**Shape:** `LeftJoin(p1, p2, expr)` for `OPTIONAL`, where `expr` is the
`FILTER` inside the optional group (rdflib moves it onto the node);
`Minus(p1, p2)`; and `Join(p1, p2)` for nested groups.

```sparql
SELECT ?s ?o ?x WHERE {
  ?s <p> ?o .
  OPTIONAL { ?s <q> ?x }
}
```

rdflib evaluates the right side of an `OPTIONAL`, and of most group joins, once
for every left row. The hook usually solves each side once instead, and
combines them on their shared variables:

- **`OPTIONAL`**
  ([`_solve_left_join`](../src/vortex_rdflib/pushdown/blocks.py#L740)): a hash left
  join ([`_left_join_rows`](../src/vortex_rdflib/pushdown/relation.py#L163)), which
  answers as SPARQL 1.1's `LeftJoin` does (§18.5). The optional group's
  `FILTER` is checked on each candidate pair, over what both sides bind. A
  conjunct over one variable that only the right side binds, in each of its
  rows, holds or fails on that side alone: one that becomes a keep
  ([Native predicates](#native-predicates)) narrows that side's match or its
  probes instead
  ([`_right_sides_own`](../src/vortex_rdflib/pushdown/blocks.py#L880)). A
  left row with no passing match is kept, with the right side's variables
  unbound. A left row that leaves a shared variable unbound (a `VALUES`
  table's `UNDEF`) is compatible with every right row on it (§18.3), and
  takes the right row's value.
- **`MINUS`** ([`_solve_minus`](../src/vortex_rdflib/pushdown/blocks.py#L907)): an
  anti-join, whose right side gives its keys as an `EXISTS` body does (see
  [FILTER (NOT) EXISTS](#filter-not-exists)). When the sides share no
  variable (under `GRAPH ?g`, the graph column alone does not count), it
  follows rdflib's rule: with no outer
  bindings (the usual top-level case) nothing is removed; with outer bindings,
  everything is removed if the right side has any row (under `GRAPH ?g`, any
  row in the same graph).
- **Group join** ([`_solve_join`](../src/vortex_rdflib/pushdown/blocks.py#L588)): a
  hash join (`_join`), which keeps both sides' duplicates, as SPARQL 1.1's
  `Join` does (§18.5). A group join the block solver declines is joined over
  its sides' solutions (see
  [Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)).
  - A shared variable a side may leave unbound (a `GROUP BY` key a
    sub-SELECT's pattern never binds, a variable only an `OPTIONAL` or some
    branches of a `UNION` bind) joins as SPARQL joins compatible solutions
    ([`_compatible_join`](../src/vortex_rdflib/pushdown/relation.py#L239)): an
    unbound value is compatible with every code, and the joined row takes the
    code the other side binds. The right rows are grouped by the shared
    variables they bind, and each group is indexed on those a left row binds
    too, so a left row that binds none of them joins the whole group. The
    rows come in nested-loop order, as the hash join gives them.
  - Such a variable on the left keys no probe, so a right side of one pattern
    is then matched whole, unless each left row binds it (an `OPTIONAL` that
    matched every row): it then keys the side as any shared variable does.
    Where no row leaves a shared variable unbound, the hash join joins them.
    A variable is unbound in a joined row only where both sides may leave it
    so.
  - A columnar right side, such as a pattern matched whole, that shares one
    variable with the left rows, bound in every row of both, is joined on
    its key column
    ([`_joined_on_key_column`](../src/vortex_rdflib/pushdown/blocks.py#L686)):
    `join_indices` pairs the left rows' key codes with it, in nested-loop
    order, and `take` gathers the side's other columns by those pairs
    ([`_join_key_column`](../src/vortex_rdflib/pushdown/relation.py#L528)).
    Only the joined rows are built, each a left row as it is, extended by
    the side's codes, so its other values may be unbound or outside the
    dictionary. A columnar left side lends its key column. The hash join
    built a tuple per row of the side and a dict over them, and a side
    matched whole may hold far more rows than the join makes. A left key
    outside the dictionary (from a `VALUES` table), several shared
    variables (under `GRAPH ?g`, the graph's column is one) and a side of
    rows keep the hash join.
  - The kernel makes a Python int of each index and code of every pair,
    where the hash join shares one tuple of a side row's codes among its
    pairs. So a join that makes more rows than both sides hold together
    keeps the hash join: `join_indices` refuses it before it builds any
    pair (`max_pairs`).
  - In BSBM BI's query 6, a producer's reviews join a `UNION` of four rating
    patterns, twice: each branch matches about 70,000 rows, matched whole,
    for 3,256 joined rows. Q6's eleven such instances take 80–96 ms instead
    of 205–266 ms, and its 40 instances 3.10 s instead of 4.62 s.
  - In BSBM BI's query 5, the second sub-SELECT groups by a `?country` its
    pattern never binds, so each of its rows joins every row of the first:
    the group is the block's, and so are the `FILTER` and the `ORDER BY`
    over it.

When the right side of an `OPTIONAL`, of a lazy group join or of an `EXISTS` is
a single pattern, [`_plan_side`](../src/vortex_rdflib/pushdown/blocks.py#L952)
counts it first, only as far as the decision needs: up to the left relation's
rows × `SETTINGS.probe_fanout` + 1
([`count_at_step`](../src/vortex_rdflib/pushdown/planner.py#L653)). It plans the
join as a BGP's join step does
([`step_rule`](../src/vortex_rdflib/pushdown/planner.py#L672)), and
[`_join_side`](../src/vortex_rdflib/pushdown/blocks.py#L1014) joins it. If the left relation
is at least `SETTINGS.probe_fanout` times smaller than that count, the pattern
is probed once per left row where each probe is a point lookup (with
`_probe_join`, which also pads unmatched `OPTIONAL` rows), and keep-scanned
where each would scan the store: matched once, narrowed to the codes the left
rows bind (a code outside the dictionary, from a `VALUES` table, joins nothing
and is left out). A probe join whose rows pass the probe budget is keep-scanned
after all. Otherwise the pattern is matched once and hash-joined, on its key
column where it shares one variable with the left rows (see the group join
above). An `EXISTS`
probes with counts capped at one row even where each would scan, unless a free
variable takes two positions, which a count cannot test.

An `OPTIONAL`'s condition is analysed before either side is solved
([`_left_join_condition`](../src/vortex_rdflib/pushdown/blocks.py#L860)): a
condition no pair can pass pads every left row and leaves the right side
unsolved, and one rdflib must evaluate (an `EXISTS` in it) hands the `OPTIONAL`
back before any native work.

rdflib's own evaluator departs from the specification on two `OPTIONAL`
shapes, where the hook gives the specification's answer
([`tests/divergences.py`](../tests/divergences.py) lists the corpus queries):

- it checks an unmatched left row a second time with only the variables its
  algebra lists for the left side bound, and it lists none for a `VALUES`
  table, so a right row of another value hides the row:
  `VALUES ?o { <http://ex/unknown> } OPTIONAL { ?s <p> ?o }` keeps the
  `<http://ex/unknown>` row, with `?s` unbound, where rdflib drops it
  whenever a `<p>` triple exists;
- it solves the group of a lazy join under the enclosing join's bindings and
  forgets them before the condition, which then errs on a left variable bound
  there: in `?x <name> ?n { ?x <knows> ?y OPTIONAL { ?y <age> ?a FILTER(?x != ?y) } }`,
  a row whose `?y` has an age takes it, where rdflib yields neither that row
  nor its padded one.

**Left to rdflib.** These shapes fall back:

- an `OPTIONAL` whose right side may leave a shared variable unbound, and a
  `MINUS` on a variable either side may leave unbound: an unbound value is
  compatible with any, which neither the hash left join nor the anti-join
  expresses ([`_shared_key_ok`](../src/vortex_rdflib/pushdown/relation.py#L155));
- an `OPTIONAL` under a binding rdflib substituted itself, in a part it
  evaluates and offers to the hook (a lazy join it solves, an `EXISTS` body),
  where the binding reaches the right side but not the left, or the condition
  reads it on the left: rdflib's evaluation encloses this one, and its check
  of an unmatched row decides;
- an `OPTIONAL` under `GRAPH ?g` whose right side alone binds `?g` (see
  [Named graphs](#named-graphs)), where rdflib's answer is the
  specification's: the group is solved with `?g` free, then joined with the
  graph's name (§18.6);
- a `FILTER` inside a side that would see a binding of an enclosing join's row
  that rdflib's filter forgets, or miss one that rdflib's filter keeps, in an
  `EXISTS` body too (see [Visibility and fallbacks](#visibility-and-fallbacks));
- an `OPTIONAL` whose filter contains `EXISTS`;
- a `MINUS` that rdflib solves once per row of an enclosing lazy join,
  `OPTIONAL` or `EXISTS`, when its right side binds a variable of that row
  that its left side does not (rdflib matches it with the row's value), or
  when its sides share no variable (whether the row binds anything decides).

## Sub-SELECTs and joins over solutions

**Shape:** `ToMultiSet(p)` over a query rather than a `VALUES` table, for a
sub-SELECT; and a `Join(p1, p2)` the block solver declines, where a side is a
`UNION` outside an aggregate ([UNION](#union)), a `BIND` or another node
rdflib evaluates.

```sparql
SELECT ?offer ?avg WHERE {
  ?offer <product> ?product ; <price> ?price .
  { SELECT ?product (AVG(?price) AS ?avg)
    WHERE { ?o <product> ?product ; <price> ?price }
    GROUP BY ?product }
}
```

SPARQL evaluates a sub-SELECT bottom-up (§18.2.1): the variables it does not
project are private to it, and the group around it joins its solutions on
those it does. rdflib solves the right side of a lazy join, of an `OPTIONAL`
and an `EXISTS` body once per row, with the row's bindings in the context, so
a sub-SELECT there sees all of them, its private variables included: above,
each offer's average would cover that offer's own price alone.

- **Sub-SELECT**
  ([`_eval_multiset`](../src/vortex_rdflib/pushdown/subselect.py#L53)): solved
  once per query and active graph, in a context that keeps only the query's
  `initBindings` ([`_alone`](../src/vortex_rdflib/pushdown/subselect.py#L135)).
  Each evaluation rdflib asks for is answered with the solutions compatible
  with the context's bindings of the variables the sub-SELECT projects: the
  rows a join with the context's row keeps. The first evaluation reads the
  solutions as rdflib makes them
  ([`_Solved.streamed`](../src/vortex_rdflib/pushdown/subselect.py#L401)), so
  a sub-SELECT evaluated once is streamed, and keeps them in the query's
  scope once it has read them to their end. The later evaluations read the
  kept solutions, through an index on the projected variables the context
  binds, built on first use. A first evaluation left before its end (an outer
  `LIMIT`, an `EXISTS` that found its row) keeps nothing, and the next one
  solves the sub-SELECT whole. Under `GRAPH ?g`, rdflib makes each named
  graph active in turn, and the sub-SELECT is solved once in each.
- **Sub-SELECTs alike**
  ([`_Solved.share`](../src/vortex_rdflib/pushdown/subselect.py#L359)): a
  sub-SELECT alike to the letter to one the query solved in the same graph
  takes the solutions that one kept instead of being solved again, as BSBM
  BI Q5's count of reviews per country and product does, once under its
  `MAX` and once beside it (vortex-rdflib#104). Each is solved on its own, so
  both have the same solutions. rdflib's own comparison of their algebra is
  quick to tell most apart, but it leaves out an operator's name (`MIN(?x)`
  equals `MAX(?x)`) and a language tag's case, which `LANG` keeps, so
  [`_shape`](../src/vortex_rdflib/pushdown/subselect.py#L93) compares those it
  finds equal to the letter. A sub-SELECT that may make a new value at each
  evaluation — one that calls `RAND`, `BNODE`, `UUID`, `STRUUID` or a
  function other than an XML Schema cast, which an application may have
  registered as anything — is solved again. So is one of a query that such
  a function runs while another is evaluated: that query is an evaluation
  of its own, over its own store and `initBindings`, with a scope of its own
  ([Caches and lifetimes](#caches-and-lifetimes)).
  rdflib's contexts of one evaluation share a blank-node map, and the
  solved sub-SELECTs are listed by its id. Each list keeps its map, so no
  later evaluation's map gets that id while the list lives.
- **Sub-SELECT of an aggregate**
  ([`_coded`](../src/vortex_rdflib/pushdown/subselect.py#L163)): a sub-SELECT
  whose query is an aggregate's solutions renamed and filtered by its
  `HAVING` — rdflib's `Project` over the [renames](#renames) and the
  `HAVING`'s `Filter` over an `AggregateJoin` the hook answers — is solved at
  once into the codes its aggregate answers with, and kept as codes: its
  group keys', its counts' and its folded terms'. An evaluation
  rdflib asks for reads them decoded, and a block joins them as they are
  (below). A group key keeps its code, and a count or a folded term the store
  lacks gets one of the query's own. Renames that bind a variable twice or an
  aggregate's, or
  that read or bind a variable the query's `initBindings` bind, and a
  computed value among them, leave the sub-SELECT streamed as above.
  - rdflib puts the `HAVING` between the renames of the `GROUP BY` keys and
    those of the projected aggregates, and reads each variable it names,
    a group key's too, through an aggregate of its own: in `HAVING
    (COUNT(?review) > 0)`, a second `COUNT`. The `HAVING` keeps the
    solutions it holds for, decided as a [FILTER](#filter) over rows of
    codes is
    ([`_having`](../src/vortex_rdflib/pushdown/subselect.py#L269)): an
    aggregate's result the store lacks is a code of the query's own, read
    as its term, and one that errs is unbound, so its test errs and the
    solution goes. The expression sees the solution's variables and the
    query's `initBindings`, as rdflib's `evalFilter` has them.
  - A `HAVING` the FILTER route leaves to rdflib (an `EXISTS`, an impure
    expression such as `RAND()`), or under a switch that leaves `FILTER`
    to rdflib, leaves the sub-SELECT streamed as above.
- **Sub-SELECT in a block**
  ([`_solve_subselect`](../src/vortex_rdflib/pushdown/blocks.py#L169)): a
  sub-SELECT beside a group (a side of a group join, an `OPTIONAL` or a
  `MINUS`) is a leaf of the block the group is
  ([`SubSelect`](../src/vortex_rdflib/pushdown/algebra.py#L226)), so the node
  over the group (an aggregate, a `FILTER`, the head) is solved in code space
  too. The block solver evaluates its `ToMultiSet` node through `evalPart`,
  which the hook answers as above: solved once, on its own, and compatible
  with the context's bindings. The solutions it projects are then a `VALUES`
  table, duplicates kept, their terms looked up as a table's are: a term the
  store lacks, such as an aggregate's value or a `BIND`'s, gets a code of the
  query's own, which joins only the same term. Those kept as codes are the
  table as they are, where the context binds none of the variables the
  sub-SELECT projects: nothing is decoded or looked up again.
  - Every variable the sub-SELECT projects may be unbound, as far as the
    block knows before it is solved, so a `FILTER` pushes nothing down onto
    them.
  - A join key that the solutions leave unbound, such as a `GROUP BY` key
    the sub-SELECT's pattern never binds, joins as SPARQL's compatibility
    has it ([group join](#optional-minus-and-group-joins)). A `MINUS` key
    the solutions leave unbound leaves the `MINUS` to rdflib.
  - Such a group refuses the block only once the solutions are solved, and
    the hook then tries the block again at each node rdflib offers it: the
    head, a `FILTER`, the `MINUS`. So where the context binds none of the
    variables the sub-SELECT projects, its table is made once per query and
    active graph, and kept in the query's scope. Under a context that binds
    one, as rdflib's `OPTIONAL` makes for each left row, the table is that
    binding's.
  - A sub-SELECT alone is a block only where every row is read: below an
    aggregate, which folds the table's codes, and below a head with an
    `ORDER BY` or a `DISTINCT`, which sorts or deduplicates them
    ([ORDER BY](#order-by)). Anywhere else it is streamed as above: a head
    that only slices is rdflib's, which stops reading it at the `LIMIT`. A
    `GRAPH` over a group that holds one is rdflib's:
    its `evalGraph` makes the graph active, and the hook takes the group
    below it.
  - The query trace records the leaf as a `block_operator_complete` event
    whose `operator` is `SubSelect`.
  - On BSBM BI 10K, Q4's second sub-SELECT on ProductType39 joins the type's
    features, a sub-SELECT, with its offers under a `FILTER NOT EXISTS`:
    524,880 pairs, of which 463,830 are kept. Counted, they take 0.41 s
    instead of 4.2 s: the `NOT EXISTS` is an anti-join in the block, not a
    check of the solutions of a join rdflib hands back. Q4's `AVG` over them
    takes 0.68 s instead of 23.7 s, folded over the block rather than by
    rdflib.
- **Join over solutions**
  ([`_eval_join`](../src/vortex_rdflib/pushdown/solution_joins.py#L52)): a
  `Join` the block solver declines, where rdflib would solve each side once (a
  join it does not evaluate lazily) or the right side is a sub-SELECT. Each
  side is solved once, through `evalPart`, so the parts the hook answers below
  it are still pushed down. The right side's solutions are held, and the left
  side's are streamed and hash-joined into them
  ([`_join_solutions`](../src/vortex_rdflib/pushdown/solution_joins.py#L511)),
  duplicates kept on both sides. rdflib puts the right side of such a join in
  a `set()` and checks every left row against every right row.
- **Narrowed join**
  ([`_narrowed_join`](../src/vortex_rdflib/pushdown/solution_joins.py#L140)):
  where the right side of such a join (not a lazy one) is BGPs, each under
  `BIND`s or none, through `UNION`s
  ([`_pattern_leaves`](../src/vortex_rdflib/pushdown/solution_joins.py#L104)),
  each BGP is matched only for the keys the left rows bind. The BGPs are
  counted first, in the active graph, each at the count of its smallest
  pattern, or one row for an empty BGP, whose one solution is empty
  ([`_leaf_count`](../src/vortex_rdflib/pushdown/solution_joins.py#L379)).
  The left side is read up to as many rows as the right side has per BGP.
  Each BGP is then joined, by the block solver, with a `VALUES` table of the
  left rows' distinct terms for its variables that every row binds to an IRI
  ([`_left_keys`](../src/vortex_rdflib/pushdown/solution_joins.py#L393)),
  a pattern at a time: next, the first pattern left that shares a variable
  with the table or a pattern before it
  ([`_narrowed_bgp`](../src/vortex_rdflib/pushdown/solution_joins.py#L434)).
  Its `BIND`s are bound over the rows that gives, by rdflib's `evalExtend`
  ([`_leaf_rows`](../src/vortex_rdflib/pushdown/solution_joins.py#L415)),
  and the rows the BGPs give are hash-joined as above. Each of those joins is
  lazy, as `algebra.analyse` makes a join with no `Join`, `Slice` or
  `Distinct` below it, so the block solver joins the pattern as a lazy join's
  one-pattern side
  ([`_plan_side`](../src/vortex_rdflib/pushdown/blocks.py#L952)). Where the
  pattern holds over `probe_fanout` times as many rows as the rows so far, it
  is probed for each, or keep-scanned where a probe would scan the store;
  otherwise it is matched whole.
  - A literal or blank-node key, a key some row leaves unbound, and a
    variable the query binds narrow nothing. A BGP with no key left, as a
    `BIND` alone is, is solved whole.
  - Past the cap, the whole right side is solved and hash-joined, the left
    rows already read included. An empty right side reads no left row.
  - The query trace records the decision as a `join_right_narrowed` event,
    with `lazy: false`.
  - On BSBM BI 10K, Q6's right side is four rating patterns holding 280,111
    rows. Narrowed to one producer's 643 reviews, they give 1,838 rows, and
    the instance takes 0.41 s instead of 1.55 s.
  - A probed pattern reads only the keys' rows. On BSBM 10K, three products'
    keys against `?review bsbm:reviewFor ?product` (100,000 rows) take 3.3
    ms, against 34 ms with the pattern matched whole. In 31 of BI Q6's 40
    instances, a producer's 108 to 643 reviews probe the rating patterns, of
    about 70,000 rows each: those instances take 8.5 s instead of 10.4 s. The
    other 9, with 817 reviews or more, match the patterns whole.
- **Lazy join of patterns**
  ([`_lazy_narrowed_join`](../src/vortex_rdflib/pushdown/solution_joins.py#L199)):
  a lazy join the block solver declines whose right side is BGPs, each under
  `BIND`s or none, through `UNION`s. rdflib solves that side once per left
  row, with the row bound, which for such a side gives its join with the
  row. The hook reads the left rows in batches instead
  ([`_batched`](../src/vortex_rdflib/pushdown/solution_joins.py#L225)), from
  `SETTINGS.chunk_start` rows, four times more per batch up to
  `SETTINGS.chunk_max`, so that a `LIMIT` above the join reads no further than
  its batch. Each batch is hash-joined with the BGPs matched for its keys, as
  in a narrowed join, and the merged row keeps the left row's terms, as
  rdflib's lazy join keeps them.
  - The BGPs are counted first, in the active graph: an empty right side
    reads no left row. Once the rows read outnumber the right side's rows per
    BGP, the whole right side is solved once and held, and that batch and the
    ones after it are hash-joined into it.
  - rdflib's lazy join substitutes the row's terms into each pattern, and the
    store finds a constant that a query's `VALUES` writes `"a"^^xsd:string`
    as the `"a"` it holds, one term in RDF 1.1 and two to rdflib's joins. A
    batch that binds a pattern's variable to a literal or a blank node
    ([`_batchable`](../src/vortex_rdflib/pushdown/solution_joins.py#L294)) is
    therefore joined row by row, as rdflib's lazy join does
    ([`_by_row`](../src/vortex_rdflib/pushdown/solution_joins.py#L320)).
  - Where a row binds a `BIND`'s variable, rdflib's lazy join keeps the row's
    term whatever the `BIND` gives, where SPARQL's join drops a row whose two
    terms differ: in `?x <p> ?y { ?x <q> ?z } UNION { BIND(<a> AS ?y) }`,
    the `BIND`'s branch keeps every row of `?x <p> ?y`, where SPARQL keeps
    only those with `?y = <a>`. A batch that binds one is joined row by row
    too, which keeps rdflib's answer. A `BIND` whose variable the context
    binds, or whose expression calls `RAND`, `BNODE`, `UUID` or `STRUUID`,
    leaves the join to rdflib, which gives each row a value of its own.
  - The query trace records each batch as a `join_right_narrowed` event with
    `lazy: true`: its number (`batch`, from 1; 0 for an empty right side),
    whether its BGPs were `narrowed` to its `keys`, it was joined
    `by_row`, or neither, joined into the whole right side, and its
    `left_rows` and `right_rows`.
  - On BSBM BI 10K, Q6's sub-SELECT joins a producer's reviews with the four
    rating patterns this way, where rdflib solved the four patterns once per
    review. Its 40 instances take 11.0 s instead of 14.2 s, each 1.13 to
    1.47 times faster. One product's 33 reviews against the same patterns
    take 7.3 ms instead of 11 ms; 3 reviews take about 4.5 ms, as before.
  - No BSBM BI or Explore query has a lazy join whose right side holds a
    `BIND` or a group of several patterns. On BSBM 10K, a producer's reviews
    against `{ ?review bsbm:rating1 ?score . ?review rev:reviewer ?r } UNION
    { ?review bsbm:rating2 ?score . ?review rev:reviewer ?r }` (1,559 rows)
    take about 125 ms instead of 360 ms, where rdflib solved the group once
    per review. One product's reviews against
    `{ ?review bsbm:rating1 ?score } UNION { BIND(0 AS ?score) }` take 7 ms
    instead of 10.5 ms.

rdflib carries some unbound variables as `None` (a `GROUP BY` key that the
group's pattern never binds), which its join compares as a term. The hash join
treats `None` as unbound: compatible with any term, and never replacing one in
the merged row. Where both rows bind a variable, the merged row takes the
right row's term, as rdflib's join does, or for a lazy join the left row's, as
rdflib's lazy join does; the two terms are equal.

rdflib's own evaluator departs from the specification on these shapes, where
the hook gives the specification's answer
([`tests/divergences.py`](../tests/divergences.py) lists the corpus queries):

- a join it does not evaluate lazily drops the duplicates of its right side:
  in `{ ?x <p> ?y . { ?x <q> ?z } } { { ?x <r> ?w } UNION { ?x <r> ?w } }`,
  each row comes once, where SPARQL yields it twice;
- a join on a `GROUP BY` key that a sub-SELECT never binds matches no row
  that binds it, where SPARQL leaves the key unbound and joins every row;
- a sub-SELECT on the right of a lazy join or of an `OPTIONAL` is solved
  under each row's bindings: its aggregates count the row's solutions alone,
  its `LIMIT` is applied per row, and a variable it does not project narrows
  it.

A sub-SELECT in an `EXISTS` body is answered from its solutions too, so its
private variables stay private there, as Oxigraph keeps them; rdflib binds
them from the row. SPARQL 1.1 defines `EXISTS` by substituting the row's
values into its pattern (§18.6), which does not say whether a sub-SELECT's
private variables are substituted.

**Left to rdflib.** A lazy join the block solver declines whose right side is
neither a sub-SELECT nor BGPs, each under `BIND`s or none, through `UNION`s
(a `FILTER`, an `OPTIONAL`, a `MINUS` or a `GRAPH` among them) stays
rdflib's: it solves the right side once per left row, under that row's
bindings. So does one whose `BIND` the hook leaves to rdflib (see above), and
a `ToMultiSet` whose shape is not rdflib's translation of a sub-SELECT.

## FILTER (NOT) EXISTS

**Shape:** a `FILTER` conjunct that is `EXISTS { body }` or
`NOT EXISTS { body }`, possibly under one `!`, whose body is a block
([`exists_shape`](../src/vortex_rdflib/filters/exprs.py#L164)).

```sparql
SELECT ?s WHERE {
  ?s <p> ?o .
  FILTER NOT EXISTS { ?s <q> ?x }
}
```

rdflib evaluates the body once per row. Instead,
[`_apply_exists`](../src/vortex_rdflib/pushdown/blocks.py#L341) runs a semi-join
(`EXISTS`) or an anti-join (`NOT EXISTS`) on the variables the body shares with
the block:

- Usually the body is solved once, and each row is kept or dropped by looking
  up its key among the body's keys
  ([`_key_set`](../src/vortex_rdflib/pushdown/relation.py#L652)): its code
  for one shared variable, the tuple of its codes for several, as
  `operator.itemgetter` reads them off a row. A body solved as columns gives
  its keys from its columns: for one shared variable, its column's distinct
  codes, from the native kernel; for several, those columns zipped. A body
  with row predicates still to apply, or held as rows or streamed pieces,
  gives them a row at a time. On BSBM 10K, a body of 82,179 rows gives its
  keys in 0.9 ms as columns and 2.2 ms as rows, where a tuple built per row
  took 20–26 ms.
- When the body holds several patterns and the block has at most
  `SETTINGS.chunk_max` rows, the body is solved for those rows alone: each
  pattern that binds a shared variable is matched with a keep, the codes the
  rows bind the variable to (`Pushed.codes`, see
  [`_resolved`](../src/vortex_rdflib/pushdown/bgp.py#L85)). On BSBM 100K, BI
  Q7's body (the offers, their vendors and the vendors' countries) takes 7 ms
  for 69 products, 43 ms for 1,006 and 61 ms for 3,872, and 185 ms whole. On
  BSBM 10K, where it takes 9 ms whole, narrowing it stops paying between 2,000
  and 9,000 products.
- When the body is a single pattern and the block is much smaller than the
  pattern's count (counted only up to the block's rows × `SETTINGS.probe_fanout` + 1),
  each row is probed instead, with `count_quads(..., limit=1)` sent in batches
  ([`_probe_exists`](../src/vortex_rdflib/pushdown/probes.py#L36)) — unless a
  variable the block does not bind takes two positions of the pattern, which a
  count cannot test: the pattern is then keep-scanned, matched once narrowed to
  the codes the block binds.
- When the body shares no variable with the block, it is a single existence
  check, solved with a one-row limit.

The body is read from rdflib's translated algebra, because rdflib removes the
body's own `FILTER`s from the parse tree
([`expr_vars`](../src/vortex_rdflib/filters/exprs.py#L82)). That algebra keeps a
`Join` with an empty `BGP` around each group of the body, at its top and under
a `FILTER`, an `OPTIONAL`, a `MINUS` or a `GRAPH`: rdflib's `simplify` never
reaches an `EXISTS` body. One empty solution joins every solution unchanged, so
the body's block holds none of them
([`_unwrap_empty_joins`](../src/vortex_rdflib/pushdown/algebra.py#L464)), and a
body of patterns solved as columns stays columns. On BSBM 10K, the products of
ProductType1 that no US vendor offers, the vendor's country tested by a body
`FILTER` as BI Q7 tests it, took 31.3 ms, a tuple made of each of the body's
82,179 solutions to join the empty `BGP`, and take 14.2 ms; the 20 BI Q7
instances took 1.00 s, and take 0.87 s.

**An equality with the block.** A body `FILTER` that equates a variable of
the body with one of the block's sees the block's bindings, so rdflib's
evaluator would decide each tuple (see *Left to rdflib* below). These two
keep the same rows when `?country` is bound to IRIs:

```sparql
FILTER NOT EXISTS { ?review bsbm:reviewFor ?product ; rev:reviewer ?r . ?r bsbm:country ?country }
FILTER NOT EXISTS { ?review bsbm:reviewFor ?product ; rev:reviewer ?r . ?r bsbm:country ?c . FILTER (?c = ?country) }
```

So the second is read as the first: `?c` becomes `?country` in the body's
patterns, and the conjunct is dropped
([`_shared_equalities`](../src/vortex_rdflib/pushdown/blocks.py#L449)). This
holds for `FILTER (?inner = ?outer)`, either way round, and for
`FILTER sameTerm(?inner, ?outer)`, where:

- the body is a `FILTER` over a BGP, which binds `?inner` in each of its
  solutions, and no other conjunct of the `FILTER` reads `?inner`;
- `?outer` is the block's, bound in every row, the body's patterns do not
  name it, and no `GRAPH` binds it;
- for `=`, every row binds `?outer` to an IRI or a blank node, as the codes'
  kind ranges show: `=` compares those as terms, and two literals by value
  (`1 = 1.0`). `sameTerm` compares terms always.

The rewrite is decided anew for each batch of rdflib's rows (below), and a
batch reuses only keys solved for the same rewrite. The fold of an aggregate
over a cross product reads its spanning `NOT EXISTS` the same way (see
[Cross products](#cross-products)): BI Q4's body
`?product bsbm:productFeature ?f . FILTER (?f = ?feature)` no longer makes
the product.

**Over rdflib's rows.** A `FILTER` over rows rdflib solves (a sub-SELECT's, a
join's the block solver declines, a block it hands back: see
[SPARQL semantics](#sparql-semantics)) would have rdflib evaluate each
`EXISTS` once per row, the row's bindings substituted into the body. The rows
are read in batches instead
([`_Batches`](../src/vortex_rdflib/pushdown/solution_filters.py#L148)), from
`SETTINGS.chunk_start` rows growing four times up to `SETTINGS.chunk_max`, so a
consumer that stops early, such as a `LIMIT`, reads no further than the batch
its last row is in. A sub-SELECT whose own `LIMIT` is below
`SETTINGS.chunk_max` is read in one batch. A batch's rows that pass the other
conjuncts are grouped by the variables they bind beyond the context's. Each
group's distinct values are looked up as rdflib's patterns would match them
([`_constant_codes`](../src/vortex_rdflib/pushdown/blocks.py#L245)), and
`_apply_exists` semi- or anti-joins them with the body as it does a block's
rows. Where one batch holds every row, a body of several patterns is solved for
those rows alone, as above. Where more rows may follow, a body solved apart
from the rows (several patterns, a pattern matched whole, a body that shares no
variable) is solved once, and its keys serve every later batch.

```sparql
SELECT ?product WHERE {
  { SELECT ?product WHERE { ?product a bsbm:Product } }
  FILTER NOT EXISTS { ?review bsbm:reviewFor ?product }
}
```

- On BSBM 10K, in memory, this query takes 83 ms instead of 1,036 ms, which
  were 10,000 evaluations of the body; with BI Q7's body of three patterns, 88
  ms instead of 3,287 ms. The 20 BI Q7 instances take 2.9 s instead of 7.8 s,
  and BI Q4 on ProductType97 6.7 s instead of 15.5 s.
- BI Q7 reads at most 1,000 products from its sub-SELECT. On BSBM 100K,
  file-backed, its 20 instances take 2.0 s, and took 3.8 s with the body solved
  whole: the one with 69 products 21 ms instead of 180 ms.
- rdflib's evaluator decides, one by one, a row whose bindings the body would
  see otherwise: one that binds nothing beyond the context, one carrying an
  unbound value as `None`, one made in another graph, and one whose binding of
  a context variable the `EXISTS` names is not the context's (a binding the
  `FILTER` forgets), the query's `initBindings` aside. So it does a group whose
  values the dictionary lookup refuses, and the group's rows on a conjunct the
  analysis or the semi-join hands back (see below). An `EXISTS` under `||` or
  another operator stays per row.
- The query trace records an `exists_over_rdflib_rows` event: the rows read,
  those decided in batches and those one by one, the batches and the rows
  kept.

**Left to rdflib.** rdflib's evaluator decides the conjunct, once per distinct
tuple of values, when a shared variable may be unbound in the block or in the
body's solutions, when the body is not a block, or when a `FILTER` in the body
sees the block's bindings, other than an equality read as above. Where such a top-level `EXISTS` conjunct's body
holds a `MINUS`, and the `EXISTS` names no variable of the block, or one the
block may leave unbound, the whole `FILTER` goes to rdflib: rdflib binds the
whole row in the body, so the `MINUS` always shares a binding. An `EXISTS`
inside `||` or another operator is decided by rdflib's evaluator too, and its
`FILTER` goes to rdflib whole when its body holds a `MINUS`. Under `GRAPH ?g`,
the whole block goes to rdflib (see [Named graphs](#named-graphs)).

## ORDER BY

**Shape:** `Project(OrderBy(block))`, possibly under `Slice` and `Distinct`,
when every sort key is a plain variable or a computed value, and
`Project(OrderBy(Extend(…(block))))` where each `Extend` is a computed value
(see [Renames](#renames)) binding a variable neither the block, the
`Extend` nodes below it nor the context binds.

```sparql
SELECT ?s ?v WHERE { ?s <p> ?v } ORDER BY DESC(?v) LIMIT 10
```

[`order_rows`](../src/vortex_rdflib/pushdown/sorting.py#L15) sorts the code rows:

1. Each sort variable's distinct codes are ranked once
   ([`rank_codes`](../src/vortex_rdflib/pushdown/sorting.py#L70)), by their
   terms' places in [the order of terms](#the-order-of-terms). They are
   decoded in one batch, in the order of their codes, which is nearly that of
   the terms of one kind, so the sort has little left to do. No rdflib term is
   built. Terms of one place share a rank.
2. A row's sort key is its tuple of ranks, negated for `DESC`. One stable sort
   orders the rows by every key.
3. With a `LIMIT` and no `DISTINCT`, only the top k rows are kept
   (`heapq.nsmallest`).

### The order of terms

`ORDER BY`, `MIN` and `MAX` use one order of all terms
([`place`](../src/vortex_rdflib/filters/ordering.py#L50)). SPARQL orders the
kinds (§15.1) and, by `<`, numbers, strings, booleans and dateTimes among
themselves; it leaves the rest open. There the order is rdflib's wherever
rdflib's comparator gives one:

1. no value (unbound, or an expression that errs);
2. blank nodes by their labels, then IRIs by their strings;
3. literals by datatype IRI, every number standing at `xsd:integer`, a plain
   or language-tagged literal at `xsd:string`; within a datatype by value, then
   those without a value (an ill-typed literal, or one of a datatype nobody
   reads) by their text.

Numbers of every type compare by their exact values, with a NaN before them
all. A dateTime or a date without a timezone is read in UTC, where rdflib puts
all of them before those that have one, against SPARQL's own `<`. Strings come
before language-tagged ones, which go by tag, then by text. Durations go by
their length, a month being the mean of the Gregorian calendar's. Two literals
with the same value, such as `1` and `1.0`, are equal in the order: `ORDER BY`
leaves them in the order of the rows, and `MIN` answers with the first.

rdflib's comparator is an order of numbers alone, or of strings alone. It is
none of all terms: it puts `"5"^^xsd:byte` before a date and the date before
`3`, by datatype, but 5 after 3, by value. So a sort, a `MIN` or a `MAX` over
the three gave different answers for different orders of the rows.

A computed value among the keys is BSBM's Business Intelligence queries 3, 4
and 8: a ratio of two sub-SELECTs' aggregates, bound by an `Extend` and sorted
on, under a `LIMIT` of 10.

```sparql
SELECT ?product (xsd:float(?now) / ?before AS ?ratio) {
  { SELECT ?product (COUNT(?r) AS ?now) { … } GROUP BY ?product }
  { SELECT ?product (COUNT(?r) AS ?before) { … } GROUP BY ?product }
} ORDER BY DESC(xsd:float(?now) / ?before) ?product LIMIT 10
```

The head evaluates each computed key on the value layer
([`OverRows.results`](../src/vortex_rdflib/pushdown/computed.py#L129)): once
per distinct tuple of the codes it reads, each code parsed into a term view
once, its variables read as rdflib's evaluator reads them. The values are
ranked once, by the same order, an error first, as SPARQL orders an expression
with no value, where rdflib's sort would fail. No literal is made for them. A
key that is a variable a computed `Extend` binds is ranked as that `Extend`'s
value.

A computed `Extend` is a column of codes, the negative codes standing for
the terms it makes ([`_extend`](../src/vortex_rdflib/pushdown/head.py#L196));
an error leaves the row's variable unbound. The columns the sort reads are
made before it; the others are made after the cut, for the rows the window
keeps, and not at all for a variable no solution carries. Under `DISTINCT`,
which compares them, every column is made before the sort. The trace reports
the columns as `computed_columns_complete`: how many, over how many rows,
and how many distinct keys they evaluated. Without a sort, an `Extend` is
the chain's ([Renames](#renames)), which streams rdflib's solutions; the
head would hold every row.

A head that sorts reads every row of its block, so below it a sub-SELECT
alone is the table of its solutions, and a `UNION` is a block, as below an
aggregate
([Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)).
BSBM's Business Intelligence query 7 ranks a type's products by their offers
in a sub-SELECT of its own:

```sparql
SELECT ?product {
  { SELECT ?product {
      { SELECT ?product (COUNT(?offer) AS ?offerCount) { … } GROUP BY ?product } }
    ORDER BY DESC(?offerCount) LIMIT 1000 }
  FILTER NOT EXISTS { … }
}
```

The head sorts the count's codes, where rdflib's `evalOrderBy` sorted its
decoded solutions: 9,991 of them, with 54,668 literal comparisons, on
BSBM BI 10K. There Q7's 20 instances take 1.54 s instead of 2.34 s, and its
six heaviest 75–125 ms instead of 180–246 ms. A head that only slices stays
rdflib's, which stops reading the sub-SELECT's solutions at its `LIMIT`.

**Left to rdflib:** `ORDER BY` on an expression that is rdflib's to evaluate
(`RAND()`), and the sort above an `Extend` of one, of one that calls an
application's function, or that binds a
variable the block or the context binds, which rdflib's `merge` rebinds.

## VALUES

**Shape:** `ToMultiSet(values)`, an inline table used as a block leaf, usually
the left side of a group join.

```sparql
SELECT ?s ?o WHERE {
  VALUES ?s { <s1> <s2> <s3> }
  ?s <p> ?o .
}
```

[`_solve_values`](../src/vortex_rdflib/pushdown/blocks.py#L135) turns the table into
a relation, which then joins like any other:

- All constants are looked up in one `TermDict.encode_many` call
  ([`_constant_codes`](../src/vortex_rdflib/pushdown/blocks.py#L245)), spelled the
  way the dictionary stores terms
  ([`canonical_spelling`](../src/vortex_rdflib/terms.py#L175)). An IRI of no
  IRI's form is not looked up, and a spelling vortex-rdf's parser refuses
  reads as absent ([`codes_of`](../src/vortex_rdflib/boundary.py#L86)): no file
  holds either.
- `UNDEF` becomes an unbound value.
- A constant the dictionary does not hold, refused or not looked up, gets a
  private negative code
  ([`ForeignTerms.code`](../src/vortex_rdflib/query_scope.py#L55)). It joins
  nothing but the same term computed by the query,
  and is still returned as written; a probe that would name one the parser
  refuses is not sent.
- Rows that contradict an outer binding are dropped, as in rdflib.
- Rows whose term fails a `FILTER` conjunct pushed down to the table are
  dropped, even where a pattern that binds the variable tests it too. Each
  distinct term is tested once, as the query writes it, which is the term
  rdflib binds
  ([`constant_predicate`](../src/vortex_rdflib/filters/__init__.py#L650)).

A constant is the term the query writes: `"01"^^xsd:integer` joins the file's
`"01"`, and not its `"1"`. rdflib's parser respells a bare number, `1E0` as
`"1.0"^^xsd:double`, so a double the file writes `"1E0"` is found by the
constant `"1E0"^^xsd:double`.

## Named graphs

Every pattern is matched as a quad pattern. Its graph position comes from the
current [`_GraphScope`](../src/vortex_rdflib/pushdown/algebra.py#L17):

- Outside any `GRAPH`, it is the graph the query runs on
  ([`_active_scope`](../src/vortex_rdflib/pushdown/algebra.py#L31), which asks
  [`_graph_n3`](../src/vortex_rdflib/store.py#L188)): `None` (all graphs) for
  a union default graph, `""` for the default graph of a `Dataset` without
  union, or a graph's name.
- Under `GRAPH <iri>`, it is that graph's name.
- Under `GRAPH ?g`, it is a wildcard, and `?g` is bound from the graph column
  of the match.

A graph name vortex-rdf's parser rejects names no graph of the file: a relative
IRI (`GRAPH <zz>` without a BASE), or the IRI rdflib builds from a literal it
binds a `GRAPH` variable to. The pushdown leaves its block to rdflib, and the
store matches nothing for it.

```sparql
SELECT ?g ?s WHERE { GRAPH ?g { ?s <p> ?o } }
```

A `Graph` node matches nothing itself. `_solve_block` solves the block below it
with a new scope ([`_graph_scope`](../src/vortex_rdflib/pushdown/algebra.py#L39)), so
a nested `GRAPH` simply replaces the outer one. Under `GRAPH ?g`,
`_pattern_terms` maps `?g` to the fourth column, which makes it an ordinary
variable: it is joined, filtered, grouped, sorted and decoded like any other.
Two patterns under the same `GRAPH ?g` join on `?g`, which is exactly the
requirement that they come from the same graph.

`GRAPH ?g` only covers named graphs, so default-graph rows have to be dropped.
The default graph's name is the empty string, which sorts before every term:
its code is 0, and every named graph has a higher code.
[`_exclude_default_graph`](../src/vortex_rdflib/pushdown/matching.py#L491) adds a keep
with that range on the graph position, so default-graph rows never leave
vortex-rdf.

For `ASK` and `COUNT`, [`_peel_graph`](../src/vortex_rdflib/pushdown/algebra.py#L56)
looks through `GRAPH <iri>`, so their single-pattern shortcuts also work inside
a named graph.

**Left to rdflib:**

- `FILTER (NOT) EXISTS` under `GRAPH ?g`: rdflib evaluates the body in the
  active graph, and under a graph variable there is no single active graph;
- under any `GRAPH`, an `EXISTS` that rdflib's evaluator decides (one under
  another operator or in an `OPTIONAL`'s condition): rdflib would match its
  body in the query's graph
  ([`_reject_graph_exists`](../src/vortex_rdflib/pushdown/blocks.py#L561));
- a `GRAPH` variable bound to something that cannot name a graph, such as a
  literal;
- a `GRAPH ?g` group none of whose patterns is matched in its scope (an empty
  group, a `VALUES` table, a `GRAPH` of another graph), or with an `OPTIONAL`
  or `MINUS` that has one on its right side only: rdflib repeats such a part
  once per named graph, which a join with a part matched in the scope also
  does here ([`Block.carries_graph`](../src/vortex_rdflib/pushdown/algebra.py#L101));
- an `OPTIONAL` under `GRAPH ?g` whose right side alone binds `?g`, and a
  `MINUS` likewise where its two sides share a binding (otherwise it removes
  nothing and stays in the pushdown): rdflib matches that `?g` against any
  term and joins the graph in only after the group is solved.

When rdflib evaluates a `Graph` node itself (with
`VORTEX_RDF_PUSHDOWN_OPS=bgp`, for example), it changes `solution.ctx.graph`
while it yields rows. The hook then gives each solution its own context, so
that change cannot leak into later rows
([`_pushed_graph`](../src/vortex_rdflib/pushdown/solutions.py#L117)).

## Caches and lifetimes

Nothing a query computes about terms outlives it
([`query_scope`](../src/vortex_rdflib/query_scope.py)). The decoded terms,
the negative codes of
constants outside the dictionary, whether a blank node names a graph, and
the values of the expressions of one variable that FILTERs and aggregates
compute per code all
live in the query's scope, as do the solutions of each sub-SELECT, one set
per active graph, and the table of each that is a leaf of a block, made in a
context that binds none of its variables
([Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)). That scope is a `ContextVar`:
[`_eval_scoped`](../src/vortex_rdflib/pushdown/hook.py#L105) opens it when rdflib
offers the query node, and it stays current around each step of a lazy result
([`_scoped_iterator`](../src/vortex_rdflib/pushdown/hook.py#L184)). It is dropped
when the last solution is produced, or when the result is closed or
garbage-collected. A query run while another is evaluated, as an
application's SPARQL function can run one, gets a scope of its own. rdflib's
contexts of one query evaluation share one blank-node map
(`QueryContext.bnodes`), which the scope keeps, and the hook opens another
scope for a node offered with another map
([`_eval_part`](../src/vortex_rdflib/pushdown/hook.py#L60)). So a prepared query
run that way under other `initBindings`, or over another store, solves its
sub-SELECTs again instead of taking the solutions kept for the same algebra
node (vortex-rdflib#108). It runs under the outer query's cancel token and
adds its events to that query's trace. The scope holds the query's cancel token too
(`QueryScope.cancel`), copied from the token current when the query starts, so
a lazy result keeps the token of the query that made it, and the token goes
with the scope. `Store.triples()` called outside a query (rdflib's non-SPARQL
API) keeps its decodes for that call alone, and reads the cancel token current
when its iteration starts.

The store itself keeps fixed-size structure only: each term kind's code range,
the default graph's code, the indexes the file holds, and one context per
graph of the file. vortex-rdf keeps a bounded cache of the dictionary windows
a mapped store reads; the operating system's page cache holds the rest.

## vortex-rdf primitives

vortex-rdf opens a file-backed store memory-mapped.

| Primitive | Where it is used |
| --- | --- |
| `match_codes`, `count_quads` | Every pattern match and count. |
| `count_quads_many`, `match_codes_many` | Counting several scanning patterns at once ([`_count_patterns`](../src/vortex_rdflib/pushdown/planner.py#L31)); batched probes for joins, `OPTIONAL` and `EXISTS` ([`_run_probes`](../src/vortex_rdflib/pushdown/probes.py#L176)), whose answers are pulled one at a time as the join reaches them ([`_batch_answers`](../src/vortex_rdflib/pushdown/probes.py#L300)). `lookahead=` sets how far ahead of the pulls a batch of scanning probes runs; a batch of point lookups keeps the binding's default ([`_in_a_batch`](../src/vortex_rdflib/pushdown/probes.py#L235)). |
| `match_code_chunks` | The chunks a streamed join step is fed from and the chunks of a pattern that repeats a variable ([`variable_chunks`](../src/vortex_rdflib/pushdown/matching.py#L304)), and the chunks `Store.triples` reads a large pattern in ([`_code_matches`](../src/vortex_rdflib/store.py#L488)). |
| `keep=` on a match or count | What the order of the codes settles of a FILTER ([`native_restriction`](../src/vortex_rdflib/filters/native.py#L547)), dropping the default graph under `GRAPH ?g` ([`_exclude_default_graph`](../src/vortex_rdflib/pushdown/matching.py#L491)), the codes a keep-scan joins on ([`_keep_scan`](../src/vortex_rdflib/pushdown/planner.py#L840)), exact `ASK` and `COUNT` answers. |
| `limit=` on a match or count | `LIMIT` over a single pattern ([`_limit_reaches_match`](../src/vortex_rdflib/pushdown/matching.py#L353)), `ASK`, `EXISTS` probes, the existence probes of a join in a fixed graph, the counts that only decide probe or match ([`_count_pattern`](../src/vortex_rdflib/pushdown/matching.py#L156)), a keep-scan's match (one row past the budget) and `Store.triples`' first match of a pattern (one row past a chunk). `offset=` is not used: an `OFFSET` is applied to the code rows. |
| `TermDict.filter_ranges_all`, `TermPredicate` | The code ranges that pass a variable's comparisons, language and datatype tests and prefixes ([`native_restriction`](../src/vortex_rdflib/filters/native.py#L547)). |
| `TermDict.filter_codes` | FILTER predicates over the codes a query produced ([`evaluate`](../src/vortex_rdflib/filters/native.py#L232)). |
| `TermDict.filter_codes_all` | A variable's FILTER predicates that read the same codes, in one call ([`_steps`](../src/vortex_rdflib/filters/__init__.py#L300)). |
| `TermDict.encode` | The terms of every pattern, each once per query ([`_coded`](../src/vortex_rdflib/pushdown/matching.py#L422)). |
| `TermDict.encode_many` | `VALUES` constants and the values of an aggregate ([`_view_codes`](../src/vortex_rdflib/pushdown/blocks.py#L219)), and the IRIs of an IRI equality or inequality ([`_iri_codes`](../src/vortex_rdflib/filters/native.py#L210)). |
| `TermDict.decode_many` | Decoding results ([`_prime_decode_cache`](../src/vortex_rdflib/store.py#L564)) and the terms `ORDER BY` ranks ([`rank_codes`](../src/vortex_rdflib/pushdown/sorting.py#L70)). |
| `TermDict.sections`, `values_of_codes` | The numbers of a column of codes, for a FILTER's comparison and an aggregate's fold ([`column_numbers`](../src/vortex_rdflib/filters/columns.py#L90)). |
| `TermDict.prefix_range` | The code range of each term kind ([`KindRanges`](../src/vortex_rdflib/terms.py#L321)). |
| `U64Column.distinct`, `value_counts` | `DISTINCT` over one variable and a variable's candidate codes ([`_distinct_codes`](../src/vortex_rdflib/pushdown/relation.py#L372)), the keys of an `EXISTS` or `MINUS` body sharing one variable ([`_key_set`](../src/vortex_rdflib/pushdown/relation.py#L652)). |
| `U64Column.group_ids`, `fold_by_group` | The groups of an aggregate's rows, their counts and distinct codes ([`Partition`](../src/vortex_rdflib/pushdown/partition.py#L17)), and each group's sum, least and greatest number ([`Numbers.fold`](../src/vortex_rdflib/filters/columns.py#L83)). |
| `U64Column.join_indices`, `take` | The columnar join ([`_join_columns`](../src/vortex_rdflib/pushdown/relation.py#L462)), which passes the pair budget as `max_pairs=` past the product bound, so the kernel counts the pairs before it builds any; compacting a match to the rows a FILTER keeps ([`_compact_pattern`](../src/vortex_rdflib/pushdown/matching.py#L601)), intersecting code sets ([`intersect`](../src/vortex_rdflib/keeps.py#L45)). |
| `U64Column.equal_rows` | The rows of a chunk where the positions of a repeated variable agree ([`_agreeing`](../src/vortex_rdflib/pushdown/matching.py#L324)), the pairs of a join that agree on its other shared variables ([`_matching_rows`](../src/vortex_rdflib/pushdown/relation.py#L477)). |
| `U64Column.join_count` | The shared variable a join pairs its rows on ([`_join_variables`](../src/vortex_rdflib/pushdown/relation.py#L508)), the pairs of a join of Python rows, counted before it is built ([`_hash_join`](../src/vortex_rdflib/pushdown/relation.py#L431)). |
| `U64Column.groups`, `CodeGroups.count` and `gather`, `U64Column.slice` | A streamed join step: the grouped side, the pairs and the columns of each slice or chunk, and the slices of the fed side ([`_streamed_step`](../src/vortex_rdflib/pushdown/streaming.py#L99), [`_gather_pieces`](../src/vortex_rdflib/pushdown/streaming.py#L20), [`_slices`](../src/vortex_rdflib/pushdown/relation.py#L579)); each group's codes of a column an aggregate folds ([`gather`](../src/vortex_rdflib/pushdown/partition.py#L80)). |

## Switches

| Variable | Effect |
| --- | --- |
| `VORTEX_RDF_DISABLE_PUSHDOWN=1` | Do not register the hook: rdflib evaluates every node. |
| `VORTEX_RDF_PUSHDOWN_OPS=<list>` | Only take the listed algebra nodes (`BGP,Filter,Project,...`); `bgp` means basic graph patterns only. |
| `VORTEX_RDF_FILTER_FAST=0` | Send every FILTER value through rdflib's evaluator (still once per distinct value). |
| `VORTEX_RDF_NATIVE_FILTERS=0` | Decide no FILTER conjunct in vortex-rdf: no `filter_codes`, `filter_codes_all` or `filter_ranges_all` calls and no keeps from filters, every value goes through the Python routes. |
| `VORTEX_RDF_PAIR_BUDGET=<n>` | The most row pairs one join step of a basic graph pattern builds at once, an integer of at least 0 (default 16,777,216). A step over it is streamed, reordered around or left to rdflib (see [Basic graph patterns](#basic-graph-patterns)); `0` puts every step that makes a row over it. |
| `VORTEX_RDF_TRACE_QUERY=1` | Print the plan of every query the hook takes to stderr, one JSON line per step, prefixed `VORTEX_RDF_QUERY_TRACE`: patterns counted, matched or probed, join strategies, filter keeps and prunes, every native call, rows decoded. `VORTEX_RDF_TRACE_QUERY_ID` labels the lines of one query. |

Every variable is read in [`settings.py`](../src/vortex_rdflib/settings.py),
which says when, by one parser per kind of value: an on/off switch takes `1`,
`true`, `yes` or `on`, and `0`, `false`, `no` or `off`; a size takes an
integer in ASCII digits. Nothing is read on import. Each time a store is constructed or the
hook registered, [`apply_switches`](../src/vortex_rdflib/settings.py#L288)
reads every switch but the trace — the README lists the ablation and debugging
ones too — before it changes any setting; each moves a setting away from its
default and never back, and a value it refuses raises `ValueError` naming the
variable. The trace switch is read once per query, when the query starts, and
the trace is kept on the query's scope
([`QueryTrace`](../src/vortex_rdflib/trace.py#L27)): its planning and each
step of its result, in whatever thread reads it, are one trace, numbered
from 1. From Python,
`register_sparql_pushdown()` and
[`unregister_sparql_pushdown`](../src/vortex_rdflib/pushdown/hook.py#L56) turn
the hook on and off, and every setting the planner decides by — the pair
budget, the probe fan-out, batch and chunk sizes, the filter routes — is a
field of `vortex_rdflib.settings.SETTINGS`, read when each decision is made.

## Tests

The tests check that the hook never changes an answer, except where rdflib
and SPARQL 1.1 disagree ([SPARQL semantics](#sparql-semantics), the
aggregates under [SUM, AVG, MIN, MAX and SAMPLE](#sum-avg-min-max-and-sample),
the `OPTIONAL` shapes under
[OPTIONAL, MINUS and group joins](#optional-minus-and-group-joins), and the
shapes under
[Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)):

- [`tests/test_filter_spec.py`](../tests/test_filter_spec.py) checks those
  answers: a table of the cases where rdflib and the specification part ways,
  and the FILTER tests of the W3C SPARQL test suite
  ([`tests/data/w3c_filter_cases.json`](../tests/data/w3c_filter_cases.json),
  derived as [`tests/data/W3C-NOTICE.md`](../tests/data/W3C-NOTICE.md) says).
- [`tests/pushdown/test_pushdown.py`](../tests/pushdown/test_pushdown.py) runs every query shape
  twice, with the hook and with rdflib's default evaluator, and compares the
  results — on the corpus queries where rdflib breaks SPARQL 1.1, with rdflib's
  answer corrected by the rows the specification drops or adds
  ([`RDFLIB_DIVERGES`](../tests/divergences.py), each with its reason and the
  operator it is about: a `FILTER`, an `OPTIONAL`, a group join, a
  sub-SELECT or an aggregate; a forcing that leaves that operator to rdflib
  expects rdflib's answer). It covers file-backed and in-memory stores, stores with each
  secondary index, and every code path forced on its own (file-backed): probe
  joins only, batched probes only, basic graph patterns only, expressions by
  rdflib's evaluator only, and no native filters. File-backed and in memory, it also
  forces a pair budget of 0, which puts every join step that makes a row over
  it; the same with pieces of one and of three rows, which streams every last
  step that shares a variable, and with counts that make the rows they hold
  distinct after every piece; and keep-scans for every join step that
  shares a variable. Each forcing is one row of a table,
  [`FORCINGS`](../tests/pushdown/test_pushdown.py#L117): the settings it overrides and
  the corpora and stores it runs over. A test checks in the trace that each of
  these forcings reaches its path.
- [`tests/pushdown/test_pushdown_aggregates.py`](../tests/pushdown/test_pushdown_aggregates.py)
  checks `SUM`, `AVG`, `MIN`, `MAX` and `SAMPLE`: the numeric folds against
  Oxigraph's, each departure from rdflib against both answers, the folds
  rdflib gets right against rdflib's over the same rows (grouped, ungrouped
  and under `OPTIONAL`, file-backed and in memory), a `MIN` or `MAX` beyond
  numbers against the ends of values written down in order, a `MIN` or `MAX`
  of an expression that is an error on a row against Oxigraph's, and that the aggregates left to rdflib
  go back to it. It checks against Oxigraph that a `GROUP BY` over no rows
  has no solution, whether the hook folds its groups or rdflib's aggregates
  do, beside a pattern, under a count, a `UNION`, an `OPTIONAL`, a `MINUS`
  and an `EXISTS`, and that a group of rows whose solution binds nothing is
  kept. On BSBM BI Q8's shape it checks that the query decodes the products
  it answers alone, no price, that no price and no average is parsed, and
  that an average only a `FILTER` or a `HAVING` reads makes no literal. A
  sum and an average are one term alone and joined, written as rdflib writes
  it but for an infinity. The folds of
  a cast of a variable's string read each value from its term's spelling,
  parsing no view but an escaped spelling's, and answer as from the views.
  Over a columnar body grouped by at most one variable, it checks that the
  folds read no row one by one, each group as Oxigraph has it, and that a
  group folds in row order: its `SAMPLE` is its first value, its
  single-precision `SUM` that order's.
- [`tests/pushdown/test_pushdown_native_folds.py`](../tests/pushdown/test_pushdown_native_folds.py)
  checks the folds of the numbers the dictionary keeps by code against the
  folds of the terms: `SUM`, `AVG`, `MIN` and `MAX`, plain and `DISTINCT`, of
  a variable and of its casts, over integers, decimals, floats, doubles and
  prices, zeros of both signs, infinities, NaN, sums past 64 bits, ill-typed
  literals, strings, IRIs and unbound rows, by one group and several, the
  answers equal as written. It counts the terms decoded: none but the keys
  and the extremes, and of a group with one ill-typed price, that price.
- [`tests/pushdown/test_pushdown_grouping.py`](../tests/pushdown/test_pushdown_grouping.py)
  checks that an aggregate reads no row in Python, against Oxigraph, over
  each body a block has (a join's columns, rows, a streamed join's pieces),
  by no key, one and two: `COUNT`, of bound values, of distinct terms and of
  distinct rows, and the folds; and that two spellings of a key are two
  groups, each folded in row order.
  [`tests/pushdown/test_partition.py`](../tests/pushdown/test_partition.py)
  checks the groups themselves against a plain count of the same rows, with
  unbound values, terms the dictionary lacks and weighed rows, and that a
  long stream holds about as many rows as it has distinct ones;
  [`tests/joins/test_column_batches.py`](../tests/joins/test_column_batches.py)
  that each body gives its rows as columns, a streamed one a piece at a time.
- [`tests/pushdown/test_pushdown_product_folds.py`](../tests/pushdown/test_pushdown_product_folds.py)
  checks aggregates over a cross product against Oxigraph, file-backed and
  in memory: a `NOT EXISTS` or an `EXISTS` that spans both sides, one over
  one side, none, sides with duplicates, unbound keys, empty sides, errors
  and values of several types; `DISTINCT` counts and sums of either side,
  no `GROUP BY`, and group keys from both sides or from the value side
  alone. It checks in the trace that each is folded per key row, with the
  rows and pairs it reports for BSBM's query 4 and by a value-side key, and
  that the shapes the fold leaves alone make the product. A spanning body
  that names a key in a `FILTER (?g = ?f)` or `FILTER sameTerm(?f, ?g)` is
  folded too. An integer sum under a `NOT EXISTS` reads no key row's kept
  values, while a float sum reads them in order; a decimal sum answers as
  rdflib's, and two spellings of a value are two values. It checks that the
  other conjuncts of a
  `FILTER` over the product filter their side before the fold: over one side
  or the other, constants, a variable no side binds, a comparison that errs,
  an unbound key; and that those over both sides, an `EXISTS` under `||` and
  `RAND()` make the product. Over products most of which have no offer, it
  checks that a spanning body of one pattern is read for the codes of the
  side that binds fewer of them: the offers' products in BSBM's query 4,
  the key side's one feature where that is fewer. With every such body
  probed or keep-scanned, the folded shapes still answer as Oxigraph does.
- [`tests/pushdown/test_pushdown_exists_equalities.py`](../tests/pushdown/test_pushdown_exists_equalities.py)
  checks `EXISTS` bodies that equate a variable of their own with one of the
  block's against Oxigraph, file-backed and in memory: `=` either way round,
  `sameTerm`, IRIs, a blank node and literals. Those read as a shared
  variable call rdflib's evaluator for no tuple; `=` over literals, a
  variable another conjunct reads or only an `OPTIONAL` binds, and an outer
  one the block may leave unbound keep it. It checks that `sameTerm` of two
  spellings of one integer is false, as the specification has it, and that
  a batch of rdflib's rows reuses only keys solved for its own reading.
- [`tests/pushdown/test_pushdown_exists_empty_joins.py`](../tests/pushdown/test_pushdown_exists_empty_joins.py)
  checks that BSBM BI Q7's `NOT EXISTS` and `EXISTS`, the vendor's country
  tested by a body `FILTER`, keep rdflib's rows with their body solved as
  columns, none of its solutions made a tuple; and that bodies holding a
  `FILTER` on a variable of the row, an `OPTIONAL`, a `MINUS`, a nested group
  or sub-SELECT, or an empty group keep rdflib's rows, file-backed and in
  memory.
- [`tests/pushdown/test_pushdown_exists_rows_at_hand.py`](../tests/pushdown/test_pushdown_exists_rows_at_hand.py)
  checks that a body of several patterns is solved for the rows of its block,
  or of one batch of rdflib's, alone, and whole, once, where there are more:
  the rows its patterns make are counted, file-backed (each kind of index)
  and in memory. Bodies holding an `OPTIONAL`, a `MINUS`, a group, a `UNION`
  or an `EXISTS` of their own answer as rdflib does, and two patterns that a
  body `FILTER` equates are still joined on it.
- [`tests/pushdown/test_pushdown_renames.py`](../tests/pushdown/test_pushdown_renames.py)
  checks [Renames](#renames): each shape against the hook's answer with the
  renames left to rdflib (grouped, ungrouped, with `HAVING`, `ORDER BY`,
  `DISTINCT`, an unbound group key, an aggregate that errs, a sub-SELECT,
  named graphs and a `BIND`, file-backed and in memory) and against
  Oxigraph's, computed values among them (a ratio of aggregates, a float
  quotient, a division by zero, a string function, a `BIND` over a pattern and
  one of a `BIND`),
  those where rdflib's arithmetic is SPARQL's against rdflib's too; that
  rdflib's `evalExtend` runs none of the renames and computed values, and
  only the `Extend` that is neither; that each chain is one step; that
  `initBindings` answer as they do through rdflib's renames; and that a
  solution projects as `FrozenBindings` does.
- [`tests/pushdown/test_pushdown_having.py`](../tests/pushdown/test_pushdown_having.py)
  checks a query's [HAVING](#having) against Oxigraph, file-backed and in
  memory: an average, BSBM BI Q6's two aggregates and its floats, a sum, an
  aggregate the `SELECT` does not name, `COUNT` and `COUNT(DISTINCT)`, a
  spread, a group key, `DISTINCT` and plain averages, no `GROUP BY`, no rows
  and no groups, `false`, an alias it sees unbound, and under a head that
  sorts; and against rdflib, doubles, which the two spell apart, and the
  shapes it leaves to rdflib. It checks that each is decided over the codes,
  once, and not over rdflib's solutions; that literals are made for the
  groups kept alone; that an aggregate written twice is folded once, a
  `DISTINCT` one apart; and that `initBindings` of the pattern reach it.
- [`tests/pushdown/test_pushdown_union_aggregates.py`](../tests/pushdown/test_pushdown_union_aggregates.py)
  checks aggregates over a [UNION](#union) against Oxigraph, file-backed and
  in memory, also over a thousand rows: `COUNT`, `DISTINCT`, the folds, group
  keys and a summed variable one branch leaves unbound, three branches, empty
  ones, duplicates, joins either side, a cross product, `FILTER`s above and
  in a branch, an equality one branch joins on and the other tests, branches
  with a group, a `VALUES` table, an `OPTIONAL` or a sub-SELECT, a `UNION`
  under an `OPTIONAL` or a `MINUS`, named graphs, `HAVING`, a join key one
  branch leaves unbound, and BSBM's query 6. It
  checks that each is the hook's, three branches as one block, that each
  branch meets the left rows as the join plans it, and that the shapes left
  to rdflib (a `BIND` in a branch, a `VALUES` branch under `GRAPH ?g`)
  answer as rdflib does; and that a `UNION` outside an aggregate keeps the
  joins over solutions.
- [`tests/pushdown/test_pushdown_subselect_codes.py`](../tests/pushdown/test_pushdown_subselect_codes.py)
  checks a [sub-SELECT of an aggregate](#sub-selects-and-joins-over-solutions)
  and an aggregate over a sub-SELECT alone against Oxigraph, file-backed and
  in memory: `COUNT`, `DISTINCT`, the folds, a key the sub-SELECT never binds,
  a sum it leaves unbound, an aggregate without `GROUP BY`, no rows with one
  and without, a `FILTER` above, two levels, a named graph, joins beside a group, a
  `HAVING` (BSBM BI Q3's, a sum that errs, an average, two conditions, a
  group key, `COUNT(DISTINCT)`, a term the store holds, `false`, none of
  the groups, no `GROUP BY`, an alias it sees unbound, under a head that
  sorts or a `DISTINCT`, in a named graph),
  and a computed value or an impure `HAVING` that leave the solutions
  rdflib's terms; and
  against rdflib where rdflib departs from SPARQL in ways the hook keeps
  (`GRAPH ?g`, blank-node keys). It checks that
  no aggregate goes back to rdflib and no table is made of the solutions
  encoded again, that a `HAVING` is decided over the codes and not over
  rdflib's solutions, and stays rdflib's with `FILTER` switched off, that
  rdflib's join over solutions reads the kept codes, that `initBindings`
  reach them and the `HAVING`, and that literal keys in several spellings,
  a blank node and terms the store lacks answer as the solutions read as
  rdflib's terms do. It checks that a sub-SELECT alike to one solved before
  in the query and graph takes its solutions, spelled apart or not, and that
  one alike but for an operator's name, one that
  makes new values or calls an application's function, one in another
  graph and one of a query run inside another are solved again, against
  Oxigraph or rdflib; and that a language tag is read in lower case.
- [`tests/pushdown/test_pushdown_sorted_subselects.py`](../tests/pushdown/test_pushdown_sorted_subselects.py)
  checks heads that sort or deduplicate a sub-SELECT alone, or a `UNION`,
  against Oxigraph, in order, file-backed and in memory: a ranked count under
  a `LIMIT` and an `OFFSET`, a key the head does not project, a computed key,
  `DISTINCT`, BSBM's query 7, a `GROUP BY` key the sub-SELECT never binds, a
  sub-SELECT of no aggregate, a key it does not project, sorts nested in a
  sub-SELECT, a `FILTER` above, and `UNION`s with a variable one branch
  leaves unbound and of sub-SELECTs. It checks that rdflib runs none of
  these heads, that `initBindings` reach the sub-SELECT as rdflib has them,
  and that a head that only slices stays rdflib's.
- [`tests/pushdown/test_pushdown_nullable_joins.py`](../tests/pushdown/test_pushdown_nullable_joins.py)
  checks group joins on a variable a side may leave unbound against
  Oxigraph, file-backed and in memory: a `GROUP BY` key a sub-SELECT never
  binds, BSBM BI query 5's shape, a key only an `OPTIONAL` binds, one both
  sides may leave unbound, two keys of which one may be unbound, a `FILTER`
  and an `ORDER BY` above, duplicates, an aggregate above, a `UNION` branch
  that leaves the key unbound, a `VALUES` table joined with a group whose
  `OPTIONAL` binds the key, and a named graph. It checks that each join is
  the block's, none over rdflib's solutions; that a key each left row binds
  plans a one-pattern side by the left rows; and the compatible join against
  a nested loop over random rows with unbound values, in its order.
- [`tests/pushdown/test_pushdown_side_columns.py`](../tests/pushdown/test_pushdown_side_columns.py)
  checks group joins with a side matched whole against Oxigraph, file-backed
  and in memory: BSBM BI query 6's shape, a side of one pattern binding no
  new variable, one or two, duplicates on both sides, left rows with
  unbound values or terms outside the dictionary, and a count by key; and
  the joins the hash join keeps: a left key outside the dictionary, a key
  the left rows may leave unbound, `GRAPH ?g`, and a join on a type whose
  pairs outnumber both sides' rows. It checks that each side is matched
  whole and paired on its key column, no row join building the rows, and
  that the others keep the hash join.
  [`tests/pushdown/test_pushdown_joins.py`](../tests/pushdown/test_pushdown_joins.py)
  checks the key-column kernel against a nested loop, in its order, with a
  left key column built from the rows or given, and the shapes it declines,
  more pairs than both sides' rows among them.
- [`tests/pushdown/test_pushdown_repeated_variables.py`](../tests/pushdown/test_pushdown_repeated_variables.py)
  checks a pattern that repeats a variable against rdflib, file-backed and in
  memory, in chunks of one, seven and 8,192 rows: alone, joined, filtered, in
  named graphs and under a union default graph. It checks in the calls and the
  trace that the pattern is read in chunks of its variables' columns, that a
  join sees only the rows that agree, and that a `LIMIT` or an `ASK` reads no
  chunk past the one that answers it.
- [`tests/pushdown/test_pushdown_optional.py`](../tests/pushdown/test_pushdown_optional.py)
  checks the `OPTIONAL` shapes rdflib answers against the specification (a
  `VALUES` table on the left, an `UNDEF` in it, a condition reading a left
  variable) against Oxigraph, file-backed and in memory, and that the shapes
  left to rdflib go back to it.
- [`tests/pushdown/test_pushdown_solution_joins.py`](../tests/pushdown/test_pushdown_solution_joins.py)
  checks the shapes of
  [Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)
  that rdflib answers against the specification, against Oxigraph,
  file-backed and in memory; that a sub-SELECT is solved once per query and
  active graph, under the query's `initBindings`, streamed when it is
  evaluated once, and dropped with the query's scope; that a right side of
  patterns is narrowed to the left side's keys where they are few enough,
  which keys narrow it, and that a pattern far larger than the keys is probed
  for them; that a lazy join of BGPs, each under `BIND`s or none, reads its
  left rows in batches, joins a group of patterns to a batch a pattern at a
  time, reads one batch under a `LIMIT`, joins past the cap into the whole
  right side, joins a batch binding a literal or a `BIND`'s variable row by
  row, as rdflib's lazy join answers, and leaves a `BIND` of `BNODE()` to
  rdflib; and the hash join against a nested loop over random solutions
  with unbound values, and its cancel checks.
- [`tests/support.py`](../tests/support.py) holds what the test modules share:
  [`both_ways`](../tests/support.py#L71), the trace reader, and the spies over
  the native store and its term dictionary.
  [`tests/corpus.py`](../tests/corpus.py) holds the shared fixture data and
  query corpora, and [`tests/divergences.py`](../tests/divergences.py) the
  corpus queries on which rdflib's evaluator breaks SPARQL 1.1, with the
  specification's answer.
- [`tests/test_expressions.py`](../tests/test_expressions.py) checks that an
  expression has one answer: a ratio in a `FILTER`, in a `BIND` a `FILTER`
  reads and in a sub-SELECT; dates and durations added to and compared with a
  constant written in the expression, or bound by a `VALUES`, a `BIND`, a
  sub-SELECT, an `OPTIONAL` or `initBindings`; and the operators beside a
  function. It checks that an infinity one clause computes is added up,
  compared and joined with the data's as the number it is, and written as XML
  Schema spells it, and that a float keeps its spelling. A hundred random
  expressions over terms of every kind, each in thirteen clauses and forms
  ([`bench/generic/expressions.py`](../bench/generic/expressions.py)), have one
  answer each.
- [`tests/test_functions.py`](../tests/test_functions.py) checks each function
  of SPARQL 1.1 against Oxigraph, or the specification where Oxigraph departs
  from it, over terms of every kind, with one value in a `BIND`, a `SELECT`, an
  `ORDER BY`, a `FILTER` and an aggregate, and that `NOW()` is one time in a
  query; and an application's functions: how they are called, in which clause
  how often, and what an error of theirs is.
- [`tests/test_filters.py`](../tests/test_filters.py) checks the operators and
  the casts against SPARQL 1.1 as Oxigraph evaluates it
  ([`tests/oracle.py`](../tests/oracle.py)), over many literal spellings
  (ill-typed numbers, NaN, out-of-range values, language tags, custom
  datatypes, unbound values), one variable and every pair of two. Over every
  pair, a conjunct answers alike with its operands of one variable compiled
  apart, their values given and the views they alone read left out; a
  comparison decided by value keeps the rows its predicate keeps, with
  numbers whose promotion rounds added, and over numbers of each kind alone,
  and decodes no number the dictionary keeps by code; a conjunct of one
  variable keeps the rows its predicate keeps, unbound values and the query's
  own terms among them, and decodes none where vortex-rdf decides it;
  a literal compared again is not parsed again; and a cast of a variable's
  string read from a term's spelling is, at every spelling, the value the
  compiled cast computes from the term's view. Every plain numeral reads as
  the float nearest its exact value, against a reference over fractions:
  halfway points between floats and numerals a hair from them, the edges of
  the float range, and prices; and away from a halfway point it reads without
  the lexical pattern or the floats around it. A computed number is the term
  its spelling reads as, and that reads as the same number.
- [`tests/test_number_columns.py`](../tests/test_number_columns.py) checks the
  numbers read from the dictionary's value columns, over every spelling: each
  is the number the operand computes from the term, bit for bit, and a row the
  column cannot answer is left to the caller, a number that rounding twice
  might miss among them.
  [`tests/test_code_columns.py`](../tests/test_code_columns.py) checks the
  native columns of codes, with unbound values and terms the dictionary lacks.
- [`tests/test_native_filters.py`](../tests/test_native_filters.py) does the
  same for each native predicate, with every spelling of the matrix sent as
  one set of candidate codes, and end to end; and for each conjunction, that a
  keep and the conjuncts it leaves over admit the codes that pass, at every
  position. [`tests/test_keeps.py`](../tests/test_keeps.py) checks the keeps
  themselves: ranges and code sets, intersected.
- [`tests/test_range_filters.py`](../tests/test_range_filters.py) checks that a
  condition the order of the codes settles narrows what is read: the match,
  the probes, a `LIMIT`, a `COUNT(*)`, an `ASK`, a join's step, a group under
  a `UNION`, an `EXISTS` or a sub-SELECT, and an `OPTIONAL`'s side; and that a
  value vortex-rdf leaves undecided is still evaluated.
- [`tests/test_native_strings.py`](../tests/test_native_strings.py) checks
  the string shapes against Oxigraph and Python's `re`: random patterns from
  vortex-rdf's regex grammar, case folding outside ASCII, trailing newlines,
  and typed literals under `STR()`. With `VORTEX_RDFLIB_BSBM_STORE` set, it
  also runs over a BSBM store's literals.
- [`tests/test_candidate_filters.py`](../tests/test_candidate_filters.py)
  checks which codes reach vortex-rdf.
- The tests in `tests/filter_scope/` check which bindings a `FILTER` sees
  and a group's solutions carry, against rdflib's evaluator: across
  enclosing joins, `OPTIONAL`, `GRAPH ?g`, `MINUS` and `EXISTS` bodies
  ([`test_filter_scope.py`](../tests/filter_scope/test_filter_scope.py)), and
  over `VALUES` tables
  ([`test_filter_values.py`](../tests/filter_scope/test_filter_values.py));
  and which of those shapes the pushdown answers whole
  ([`test_filter_handled.py`](../tests/filter_scope/test_filter_handled.py)).
  Their query shapes are in [`tests/filter_corpus.py`](../tests/filter_corpus.py)
  and [`tests/filter_values_corpus.py`](../tests/filter_values_corpus.py).
- [`tests/test_ordering.py`](../tests/test_ordering.py) checks
  [the order of terms](#the-order-of-terms): terms of every kind written down
  in order, whatever order they come in; that it agrees with `<` wherever
  SPARQL has one, and with rdflib's comparator over each kind it orders; and
  that `ORDER BY`, `MIN` and `MAX` follow it over a `VALUES` table in several
  orders, and over the file's own literals by a pattern, a computed key, a
  sub-SELECT and a group.
- [`tests/test_order_by.py`](../tests/test_order_by.py) checks that `ORDER BY`
  ranks IRIs by their bare string and blank nodes by their label, as rdflib
  does.
- [`tests/pushdown/test_pushdown_computed_heads.py`](../tests/pushdown/test_pushdown_computed_heads.py)
  checks computed values in the head ([ORDER BY](#order-by)): each shape (a
  ratio of two sub-SELECTs' aggregates under `LIMIT`, `OFFSET` or neither,
  keys that err, a `BIND` sorted on, one of a `BIND`, a cast of `STR`,
  `DISTINCT`) against Oxigraph's answer in order, file-backed and in memory;
  that rdflib's `evalExtend` and `evalOrderBy` run for none of them; that only
  the rows the `LIMIT` keeps make their numbers literals, and a column only
  the sort reads makes none; that a string is a key too, and a `RAND()` is
  rdflib's; and that `initBindings` answer as they do through rdflib.
- [`tests/test_exact_literals.py`](../tests/test_exact_literals.py) checks that
  a literal is the term its file holds, over many spellings of dates, numbers,
  booleans and strings, file-backed and in memory, with the hook and under
  rdflib's evaluator alone: joined after a sub-SELECT, an aggregate, a
  `UNION`, a path and a `BIND`, and in an `OPTIONAL`, a `MINUS`, an `EXISTS`,
  a `DISTINCT`, a `GROUP BY` and distinct counts, against Oxigraph over the
  same data with an IRI in each literal's place; found again by `triples()`,
  `in` and `initBindings`; and as a query's constant.
- [`tests/test_query_scope.py`](../tests/test_query_scope.py) checks that
  nothing a query learns outlives it, its cancel token included. A query run
  while another is evaluated has a scope of its own: a prepared count run
  per outer row under other `initBindings`, alone, joined with a pattern or
  over another store, answers as rdflib does, under the outer query's cancel
  token and in its trace.
- [`tests/test_native_contract.py`](../tests/test_native_contract.py) pins the
  vortex-rdf API this package relies on: how stores open, what `filter_codes`
  and `filter_ranges_all` answer and leave undecided, the forms of a keep, how
  keeps and limits narrow a count, the
  batch calls' answer iterators with `lookahead`, `JoinTooLarge`, `groups` and
  `gather`, chunks and `slice`, the `take` and `run_starts` that keep the
  union default graph a set, and what an aggregate reads: the numbers of a
  column of codes, the groups of rows and their folds.
- [`tests/joins/`](../tests/joins/conftest.py) checks the order of the steps,
  the native joins on one shared variable and on several, and the pair
  budget and what it sets off: the product bound and the native count, the
  three tiers (streamed pieces, a pattern or a group of them joined first,
  rdflib finishing the rest, and the hand-back where it cannot), blocks of
  random patterns at several budgets, keep-scans, the probe tally and the
  probe lookahead, and the steps an equality conjunct links
  ([Equality joins](#equality-joins)). The answers are compared with rdflib's.
- [`tests/test_join_memory.py`](../tests/test_join_memory.py) checks that a
  streamed join holds a fraction of the memory the one-shot join does. Each
  join runs in a subprocess of its own, and its peak RSS is read from
  `/proc/self/status`, so the test is Linux only.
- [`tests/test_cancel.py`](../tests/test_cancel.py) checks cancellation: that
  a token cancelled during any native step of a query stops it before the
  next one, that the loops between native steps stop too, that a query keeps
  its own token, and that no native call is given one.
- [`tests/test_store.py`](../tests/test_store.py) checks the rdflib store API,
  `Store.triples` among it: a pattern of more than `SETTINGS.triples_chunk_rows` rows is
  read in chunks, with one chunk of codes held at a time, and a smaller one as
  one match.

## What stays with rdflib

- `UNION` outside an aggregate ([UNION](#union)), `SERVICE`, and a `BIND` of a variable its pattern does
  not bind or of an expression that is rdflib's ([Renames](#renames)). rdflib evaluates these nodes and offers the
  nodes below them to the hook, so each `UNION` branch is still pushed down,
  and a `UNION` of BGPs, each under `BIND`s or none, on the right of a join
  is narrowed to the left side's keys, a lazy join's a batch of left rows at
  a time. rdflib solves a sub-query too,
  but once per query and active graph: the hook answers each evaluation from
  its solutions (see
  [Sub-SELECTs and joins over solutions](#sub-selects-and-joins-over-solutions)).
- Property paths and RDF-star patterns.
- The patterns of a BGP that a join over the pair budget leaves (tier 3):
  rdflib's `evalBGP` joins them into each row of the relation so far, where
  the relation goes straight to the emitter.
- A node whose BGP has a step over the pair budget that no tier takes (the
  residual hand-back): tier 3 is refused there, so rdflib evaluates the node
  and offers the BGP below it to the hook alone, where tier 3 applies.
- `REDUCED`, `GROUP_CONCAT` and the other aggregates
  [Aggregates and GROUP BY](#aggregates-and-group-by) leaves, `GROUP BY` on an
  expression, and `ORDER BY` on one that is rdflib's to evaluate
  ([ORDER BY](#order-by)).
- Parsing. Every query goes through rdflib's `parseQuery` and `translateQuery`;
  use `prepareQuery` and reuse its result when the same query runs many times.

## Possible improvements

In vortex-rdflib:

- Offer an API that returns decoded tuples or code columns, for callers that
  do not need rdflib's per-row result objects.
- Rank a sort variable's numbers, dates and strings by their codes, which
  vortex-rdf keeps in the order of the values, without decoding them.
- Let `LIMIT` and `ASK` stop a probe join once it has enough rows: they stop a
  streamed join, and a chunked `Store.triples`, at the piece or chunk they have
  reached, but not a probe join.
- Re-tune `SETTINGS.probe_fanout` for batched probes, per kind of store.
- Solve a `MINUS`'s right side for the left rows alone where they are few, as
  an `EXISTS` body is.
- Keep a variable's candidate codes native end to end (sorted and unique
  without a Python set), given a sort kernel on `U64Column`.
- Read a block that is one pattern in chunks, as `Store.triples` does, rather
  than as one match.
- Guard the joins above a BGP (group joins, `OPTIONAL`, `MINUS`) with the pair
  budget: they hash-join their sides in Python and build the result whole.
- Keep a top-k over the pieces of a streamed join for `ORDER BY ... LIMIT`,
  rather than draining them into rows before sorting.

In vortex-rdf:

- Apply keeps and counts on in-memory stores column-wise instead of row by
  row.
- Make small batches cheaper, for example by running them on the calling
  thread.
- Return only the columns a pattern needs from `match_codes`.
- Add `distinct` and `value_counts` over several columns, and a semi-join
  kernel, for multi-variable `DISTINCT` and `GROUP BY`, `EXISTS` and `MINUS`.
- Evaluate string predicates directly on FSST-compressed bytes.
- Bound a `regex` call's matching work and leave the remaining candidates
  undecided, so a pattern whose automaton explodes (`^(?:a|b)*a(?:a|b){60}$`)
  falls back to Python's `re` instead of costing more natively.
- Serialize code chunks natively: SPARQL results written straight from the
  codes and the dictionary, so that a large answer needs no rdflib solution
  per row.
