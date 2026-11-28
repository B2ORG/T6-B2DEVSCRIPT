# T6-B2DEVSCRIPT
A shared dev script for B2 patches.

> [!CAUTION]
> If you came here looking for competitive patches downloads, wrong repository. Head to [B2OP](https://github.com/B2ORG/T6-B2OP-PATCH) for HR/SR, [B2FR](https://github.com/B2ORG/T6-B2FR-PATCH) for First Room.

`compile.pyw` builds a patch's debug, release and dist variants (GUI, or CLI with `--cli`).
It is stdlib-only and needs Python 3.11+ (tkinter for the GUI).

## Adding it to a patch

```
git submodule add https://github.com/B2ORG/T6-B2DEVSCRIPT devscript
```

The patch root needs `b2build.json` (the tracked project config). Open the builder
straight from the submodule; it finds the patch it is checked out in by itself:

```
python devscript/compile.pyw                 GUI
python devscript/compile.pyw --cli [opts]    command line (see --help)
```

After cloning a patch, check the submodule out with:

```
git submodule update --init
```

CI checkouts need `submodules: true` (for `actions/checkout`).

## How the patch root is found

1. `--repo-root PATH` (CLI)
2. the nearest directory above `compile.pyw` that holds `b2build.json`
3. the nearest directory above the working directory that holds `b2build.json`

## Updating a patch to a newer builder

```
git -C devscript pull origin main
git add devscript
```

Each patch pins its own builder commit, so updating one patch does not change another.
