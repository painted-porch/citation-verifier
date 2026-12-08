# citation-verifier

AI search engines cite sources, and many of those citations are wrong: the link is dead, invented, or points at the wrong article.
This package checks them before anyone reads them.
It is the code behind **On the Record**, a preregistered replication of the Tow Center's 2025 study "AI Search Has a Citation Problem"; the live study is at <https://marcus-ai.dev/on-the-record/>.

It runs on [Marcus](https://github.com/painted-porch/marcus), an open-source coordinator where independent AI agents pull tasks from a shared task board instead of being told what to do.
This package is a Marcus **extension**: a separate program that uses the board for one purpose and reaches it only over MCP (Model Context Protocol, the wire protocol for the board's tools).

## What it does

For each news excerpt it puts four cards on a Marcus board in one `create_project` call: **find** (an AI engine names the source), **verify** (a script fetches the cited page and checks it), **approve** (a person signs, for a sample of cases), and **synthesize** (the final answer, or an honest decline).
The finder and the verifier are separate pull-loop workers.
The board enforces the rules: nothing closes without its evidence, no agent verifies its own claim or its own vendor's claim, and a person signs the sampled cases.
At the end it exports one audit bundle per case: who claimed what, what the checks found, who refused what, who signed.

The full method, the result you should get and its cost are in [`REPRODUCING.md`](REPRODUCING.md).

## Install

Python 3.11 or newer.

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

That installs the package, its one dependency [`marcus-toolkit`](https://pypi.org/project/marcus-toolkit/) (the MCP client every Marcus extension uses), and the development tools.
Console scripts: `tow-seed`, `tow-finder`, `tow-verifier`, `tow-export`, `tow-redact`, `tow-grade`, `tow-condition-a`, `tow-condition-c`, `tow-rot-sweep`, `tow-leak-scan`.

The Marcus server is a separate program.
Clone it at the pinned release (below) and install it in its own environment; this package never imports its code.

## Kernel release

This repository pins Marcus kernel release **`v0.4.0`** (kernel contract 2.2.1, [`docs/architecture/kernel-contract.md`](https://github.com/painted-porch/marcus/blob/v0.4.0/docs/architecture/kernel-contract.md)).
CI runs the free rehearsal against exactly that release on every pull request; the release is the `MARCUS_REF` line in `.github/workflows/ci.yml`.
Move to a newer release on purpose, in its own pull request, with the rehearsal passing against it.

## Run the free rehearsal

Every moving part runs end to end with a fake engine, the model off and zero paid calls:

```bash
git clone --branch v0.4.0 https://github.com/painted-porch/marcus.git ../marcus-kernel-v0.4.0
python -m venv ../marcus-kernel-env && ../marcus-kernel-env/bin/pip install -e ../marcus-kernel-v0.4.0
KERNEL_PYTHON=../marcus-kernel-env/bin/python EXT_PYTHON=.venv/bin/python scripts/rehearsal.sh ../marcus-kernel-v0.4.0
```

It passes when the server reports its model off with no key, 13 of 13 cards are done, 4 bundles are exported, and the server log shows no request to a paid model vendor.
`EXT_PYTHON` must be an environment that cannot import kernel code; the script refuses to run otherwise, because then it would not prove the extension stands alone.

## Where it touches Marcus

Only `citation_verifier/kernel.py` imports anything from Marcus, and what it imports is `marcus_toolkit.client` (`MarcusMCPClient` and `MarcusClientError`), nothing else.
A guard test, `tests/unit/test_kernel_surface.py`, fails if any other module imports the toolkit, if anything imports kernel code, or if the list grows.
The rules behind that door are in the kernel's [`docs/architecture/extension-contract.md`](https://github.com/painted-porch/marcus/blob/v0.4.0/docs/architecture/extension-contract.md).

## The dataset never enters this repository

The Tow Center distributes its dataset encrypted to keep the excerpts away from AI crawlers.
No excerpt, fragment, encoded copy or ground-truth URL may appear here: not in code, tests, documents or commit messages.
The chatbots' answers are covered too, because a correct answer is the answer key.
That means no run of a chatbot's answer that names a case, from the dataset or from our own runs, and no link that starts the way one case's correct or cited link starts.
A real publisher's site with a real date and an invented ending still points at the article.
Test fixtures use invented articles: an invented headline, and links dated 1999 or on an `.example` site.
Before committing, run the scanner against your local copy of the dataset:

```bash
python -m citation_verifier.dataset_leak_scan             # the working tree
python -m citation_verifier.dataset_leak_scan --ref HEAD
python -m citation_verifier.dataset_leak_scan --history . # every version and every message
```

`pre-commit install` runs it on every commit when the dataset is on your machine.
When this repository was split out of the Marcus repository, every version of every file in its history was scanned, and the seven old test-fixture versions that held dataset text were removed from the copied history.

## Modules

| Module | Purpose |
| --- | --- |
| `runner` | seeds cases over MCP (`create_project` with typed seed specs and the task-type declaration), writes the ground-truth manifest |
| `kernel` | the one door to Marcus: an asynchronous client over `marcus-toolkit` |
| `worker_common` | the shared pull-loop shell both workers use |
| `finder`, `verifier` | the two live workers |
| `checks`, `fetch` | the deterministic verdict and the robots-respecting fetch cache |
| `engines` | vendor API adapters, including the free fake engine |
| `export_bundles`, `redact_bundles` | audit bundles out of the board, and dataset text out of the bundles |
| `grader`, `condition_a`, `condition_c`, `rot_sweep` | the experiment's measurement tooling |
| `dataset_leak_scan` | keeps the Tow dataset out of this repository |

## History

This code lived in the Marcus repository, under `extensions/citation_verifier/`, until December 2026 (painted-porch/marcus#943).
Its history came with it.
Issue and pull-request numbers written as `#NNN` in the code, tests and documents refer to [painted-porch/marcus](https://github.com/painted-porch/marcus), where they were written.

## License

MIT, see [`LICENSE`](LICENSE).
