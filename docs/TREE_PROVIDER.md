# A tree provider for admission and family merges

The configured `[merge] tree_command` serves admission, pairwise compatibility,
family merges, repair, re-land, and restack. It runs in the train's clone with both source
commits and their merge bases. The command can return a complete JSON merge
observation, or use the original plain tree-id comparison protocol.

```toml
[merge]
tree_command = "my-merge-engine"
tree_timeout_seconds = 120
```

With no command configured, the existing Git path remains in use. An enrolled
head still requires its native provider.

## What the command receives

| Variable | Value |
| --- | --- |
| `SVRF_MERGE_OURS` | The pull request's head, or the second head in a pair read |
| `SVRF_MERGE_THEIRS` | The base, accumulated fold, or first head in a pair read |
| `SVRF_MERGE_BASES` | The source commits' merge bases, space separated |
| `SVRF_CLONE` | The clone and working directory |
| `SVRF_NATIVE_TREE_REQUIRED` | `1` when the original head requirement must survive a moved address |
| `SVRF_MERGE_PREPARED_COMMIT` | An already prepared commit, when one exists |
| `SVRF_MERGE_ANCESTOR` | The exact original first parent when replaying a restacked commit; absent otherwise |

A native JSON read does not require a text merge to produce a prepared commit.
Fast forwards can supply the existing ancestor result. The original comparison
route continues to supply its prepared Git commit.

The original Linux command owner retains all descendants through return,
cancellation, and timeout cleanup. Admission cancellation also stops an in-flight
provider read before its slot is released.

## Source-bound JSON protocol

The command writes one JSON object on stdout. Its exit status identifies the
same result:

| `status` | Exit | `tree` | `conflicts` |
| --- | --- | --- | --- |
| `CLEAN` | `0` | Existing Git tree id | Empty list |
| `CONFLICT` | `1` | `null` | Nonempty list of paths |
| `UNOBSERVED` | `126` | `null` | Empty list |

Every result binds `base` to `SVRF_MERGE_THEIRS` and `head` to
`SVRF_MERGE_OURS`. An optional `lane_order` must equal
`[SVRF_MERGE_OURS, SVRF_MERGE_THEIRS]`. `ancestor_override` must equal
`SVRF_MERGE_ANCESTOR` when that variable is present, and be absent or `null`
otherwise. The override names an existing commit. A restack supplies the
replayed commit's original first parent; it does not assert that this commit
is a common ancestor of the current heads. The provider owns the merge read
and its evidence.

For example, a clean result is:

```json
{
  "status": "CLEAN",
  "base": "<SVRF_MERGE_THEIRS>",
  "head": "<SVRF_MERGE_OURS>",
  "ancestor_override": null,
  "lane_order": ["<SVRF_MERGE_OURS>", "<SVRF_MERGE_THEIRS>"],
  "tree": "<tree id>",
  "conflicts": []
}
```

An unavailable result also contains a nonempty `read_failure`. A conflicting
result retains the provider's exact original pair and source evidence in
additional fields. SVRF preserves the complete received object; it does not
reconstruct that evidence from paths.

The receiver refuses duplicate JSON keys, a different source pair, a changed
lane order, a status/exit mismatch, inconsistent path or tree fields, and a tree
that cannot be read from the clone's Git object database. An unavailable or
malformed result is a failed read for retry. It never becomes a merge conflict
or a successful text fallback.

## Where the result is used

Admission receives the provider before its textual preview and before running
the configured admission command. A clean return continues to the original
history and admission checks. A conflict retains its exact source result and
holds the head; it cannot be routed into a textual union repair merely because
the file matches a union pattern. An unavailable return raises the original
`ReadFailed` and leaves the head available for retry.

The same receiver serves the pairwise compatibility read. A clean native pair
is not excluded by a textual conflict. A native conflict remains a conflict
even on a configured union path, and an unreadable pair retains its failed
read.

The family fold and landing preparation use the command's existing tree
directly. Git validates the tree object and creates the commit with the
original parent order, head then accumulated base. An existing fast-forward
commit is reused only when its tree is the returned tree. This path does not
run `merge-tree` or `union_step` a second time. The original gate, fresh
landing read, and comparison between the prepared tree and gated tree remain
in force.

Repair and re-land use the same merge-step function as the family fold.
Restacking first receives the expected tree from that function, then replays
each original child commit through the configured command. For those replay
reads, `OURS` is the current replay parent and `THEIRS` is the original child
commit; `SVRF_MERGE_ANCESTOR` is that child's original first parent. Git keeps
the original author and message when it creates each linear replay commit.
The final tree must still equal the previewed tree before publication. A
native conflict or failed read at any replay stops before any branch push.

Admission passes the head's native requirement into the existing train row.
Planning, bisection, and later landing reads retain that same head requirement.
The original admission-attempt files and train receipts restore it after a
restart, even when the old address environment is absent. An original failed
read's bound `read_failure.read_basis.merge` also retains that requirement;
an unavailable read cannot silently reopen textual fallback. The existing tick
receipts retain repair inputs and their actual output commit and tree, so the
native requirement also reaches a repaired head and a published successor.
A landing preparation is retained in its existing train PR row before the
branch push. Its input pair, returned tree, and exact prepared commit carry
the same requirement when the push succeeds but the following GitHub read
fails. Admission and train restart recover that prepared head from the
original receipt before consulting a provider again.
A different head gets its own requirement. Losing the configured provider,
its observation interface, or receiving only a plain tree id cannot restore
text fallback for a head already served natively.

The existing attempt fingerprint includes the admission preparation and the
configured command's receiver, invocation, timeout, and process owner. A
changed reader therefore reopens a held precheck even when the head and base
are unchanged; the old same-base conflict shortcut cannot hide that change.

Historical `replay` reads the configured command from its temporary clone
and receives native requirements from the original admission and train
receipts. The same observed result reaches replay admission, pair filtering,
and family planning. A missing provider for a previously served head remains
`RETRY` with the original failed-read basis in the replay result.

## Original tree-id comparison protocol

A command that exits zero and prints a tree id on its first line explicitly
uses the original comparison protocol. For an unenrolled admission or pair
read, Git still supplies the merge result. For family steps, Git's tree is
compared with the proposed id; a different id retains Git's tree and records
`PROVIDER_MISMATCH`. The in-process `propose` interface remains available.

A required merge needs a source-bound observation. A plain id cannot
supply its original source pair or conflict evidence.

The optional `history.order = "tests-first"` classifier retains its original
historical-merge probe through `union_step`. That classifier is enabled by
its own configuration; `history.order = "off"` does not invoke it.

## Receipts

The original admission attempt stores the complete result under `merge`.
Pairwise receipts include `observations`; conflicting or unreadable pairs
also retain their `merge` object. Family steps and per-PR records carry the
same object, including a planning refusal that creates no family. A failed
fresh landing preparation retains its return in the `PREPARE_DIVERGED`
alert.

The landed `merges` row keeps its original `merge` commit id and stores the
provider's complete return under `merge_observation`. The configured landing
decision receives its original projection of gate, PR head, and prior merge
numbers. That projection names the retained whole receipt by path and digest;
the whole receipt keeps the native source, tree, exact pair, and prepared-head
requirement used by subsequent admission and restart reads.

Daemon ticks retain `repair_merges`, including each restack replay's exact
ancestor and received pair or failed read. The same entries bind a produced
commit to its observed tree. Existing repair, restack, re-land, and admission
check results are retained beside them in the original tick receipt.

The existing provider counters still record consultations, provider returns,
Git comparisons, and unavailable reads. This lets a deployment compare its
old textual holds with actual newly admitted and landed heads.
