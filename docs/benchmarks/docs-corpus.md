# Storing real documentation

Can a folder of files hold a large documentation set, with no database? This stores one, reads it back, and then stores the same documentation as it was three months later.

## Results

Measured on 27 December 2026 on a two-core Linux cloud machine with a local disk, with Python 3.13.

| | Three open docs sets | Ten AWS guides |
|---|---|---|
| Pages | 39,625 | 5,346 |
| Units of understanding | 83,534 | 11,171 |
| Shards, counting one list per page | 122,676 | 16,508 |
| Time to store them | 76 s | 11 s |
| Size of the shards | 358 MB, from 301 MB of markdown | 46 MB, from 39 MB |
| Space used on disk | 662 MB | 87 MB |
| Read a page, median and 95th percentile | 0.09 ms, 0.41 ms | 0.09 ms, 0.40 ms |

The open sets are the MDN, Azure and Kubernetes docs as they were on 1 and 2 October 2026.

### Three months later

The same three sets as of 24 to 27 December were stored on top: 41,221 pages, of which 1,746 were new and 12,909 had changed.

| | |
|---|---|
| Time | 47 s |
| New shards | 37,650 |
| New data | 115 MB, from 323 MB of markdown |

Every earlier version of a page can still be read. At the end, all 160,326 shards were read back and matched their addresses, which took 9 seconds.

### One at a time, or together

`put()` rewrites the index for every new shard, so it slows down as a store grows. `put_many()` updates the index once.

| Shards | `put_many()` | `put()` each |
|---|---|---|
| 2,000 | 1.0 s | 3.3 s |
| 10,000 | 4.6 s | 32.5 s |
| 20,000 | 10.0 s | 105.9 s |

## What this doesn't show

- **Nothing here is search.** It reads pages by address. Finding the right page is the job of an index or a retriever.
- Reads were made soon after the writes, so the system had most files in memory. A cold disk is slower.
- Small files take whole disk blocks, which is why the space used is nearly twice the size of the shards.
- The whole index is one file, 11.5 MB at 160,326 shards. `by_scope()` loads all of it, and so does every single `put()`.
- All of it ran on one machine, against local files. S3 was not measured.
- Tokens are estimated, not counted.

## Units of understanding

A page isn't cut every so many words, or at every heading. A unit covers one concept, whatever it takes to cover it: sometimes a whole page, often a concept with its code, or a procedure with the step that checks it. Code, tables and images stay with the prose that explains them, and a section that depends on its parent carries it along. The rules are in [`benchmarks/docs_units.py`](../../benchmarks/docs_units.py). They use only the structure of the page.

In a unit that opens with code, a table or an image, nothing introduces it but its headings. That happens in 0.7% of the units in the open sets, and 0.5% in the AWS guides. Code that is longer than a unit is left whole.

## Run it yourself

```bash
pip install -e .
R=kubernetes/website; N=k8s
git clone --filter=blob:none --no-checkout --single-branch --shallow-since=2026-10-01 https://github.com/$R repo
OLD=$(git -C repo log --format=%H | tail -1)
git -C repo worktree add --detach "$PWD/old/$N" "$OLD"
git -C repo worktree add --detach "$PWD/now/$N" HEAD
python benchmarks/docs_corpus.py old --later now
```

`mdn/content` and `MicrosoftDocs/azure-docs` work the same way. For AWS guides:

```bash
python benchmarks/fetch_aws_docs.py aws codedeploy/latest/userguide lambda/latest/dg
python benchmarks/docs_corpus.py aws
```

The ten guides were S3, Lambda, CodeDeploy, Athena, OpenSearch Service, DMS, Neptune, EMR, WAF and IoT Core. The documentation belongs to its owners and isn't included here.
