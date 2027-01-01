# dead-letter-pst

Optional native reader that lets [dead-letter](../../README.md) convert Outlook
`.pst` archives. It wraps Microsoft's MIT-licensed
[`outlook-pst`](https://github.com/microsoft/outlook-pst-rs), pinned to revision
`c27b280ae59b`, in a small Python extension.

It is a separate package so that `dead-letter` itself stays pure Python. It is
not published on PyPI; build it from this directory.

## Build and install

You need Rust 1.83 or later. Install into the environment that runs
`dead-letter`:

```bash
uv pip install ./packages/dead-letter-pst
# or, for development, with the environment activated
uvx maturin develop --release --manifest-path packages/dead-letter-pst/Cargo.toml
```

`dead-letter convert archive.pst` then finds it by itself. It is not a dependency
or extra of `dead-letter`, so `uv sync` in this repository removes it again.

## What it does

| Function | Result |
| --- | --- |
| `inspect_pst(path, max_folders, max_items)` | The folders and items of the archive, without opening any item |
| `extract_message(path, node_id, max_bytes, max_parts, max_depth, max_embedded)` | One message with its recipients and attachments |

Both return plain `dict`, `list`, `str`, `bytes`, `int`, `bool` and `None`
values. Text that the archive stores in a code page is returned as `bytes`. An
error is a `ValueError` whose only argument is a fixed code, never text from the
archive: `ost_unsupported`, `pst_invalid_format`, `pst_unreadable` or
`pst_budget_exceeded`.

Each folder has `node_id`, `parent_node_id` (`None` for the top folder) and its
`path`, a list of names. `message_class` is `None` when it cannot be read and empty when the item has
none.

- The archive is opened for reading only.
- `max_bytes` counts what is stored, before it is loaded or copied. Sizes that the
  archive states are not trusted.
- An attachment whose own method differs from the one in the table of its message
  is reported as unreadable, and nothing of it is loaded.
- Linked files and web links are listed by name; their paths are not read out.
- OLE objects are listed by name; their contents are not returned.
- `.ost` files are refused.

**Do not import this module in a process you want to keep.** Archives are
untrusted, and a malformed one can crash the native parser or use up memory.
`dead-letter` loads it only in short-lived worker processes.

## Test

```bash
cargo test --manifest-path packages/dead-letter-pst/Cargo.toml --locked
```

The tests need no Python. `tests/data/Empty.pst` is the sample archive of
`outlook-pst`, unchanged.

## License

Apache-2.0. `LICENSE` also holds the MIT notice of `outlook-pst`, which covers the
linked code and `tests/data/Empty.pst`. All other linked crates are available
under MIT or Apache-2.0 terms.
