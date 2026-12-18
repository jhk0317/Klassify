"""A fake of the Hugging Face download CLI in the vLLM image, for the remote helper's tests (L5).

The docker shim in test_lambda_ssh hands it `docker run ... -v HOST:/root/.cache/huggingface --entrypoint E IMAGE
download ...`. It parses the arguments the way that CLI does and writes the repository files they select into HOST in the
hub layout vLLM reads offline: hub/models--<org>--<name>/blobs/<hash> and snapshots/<revision>/<file> -> that blob.

  hf (the image's huggingface_hub >= 2.0, typer): options may come anywhere; --include and --exclude take one value each
      and repeat; the positionals after the repo id are FILENAMES. With filenames, --include and --exclude are ignored
      (with a warning) and the filenames are the allow patterns; a single filename is fetched as that file alone.
  huggingface-cli (huggingface_hub < 1.0, argparse): --include and --exclude take every value up to the next option
      (nargs="*"), and a repeated flag keeps only its last values.
Patterns match the way huggingface_hub's filter_repo_objects does (fnmatch; a pattern ending in "/" matches under it).
When nothing matches, nothing is written and the exit is 0, as live run 3 saw. Nothing here reaches a network.
"""
import fnmatch
import hashlib
import os
import sys

# A repository like Qwen/Qwen2.5-1.5B-Instruct: the controller's dry run fetched these 10 files with one --exclude per
# pattern, and none with the patterns after a single --exclude.
QWEN_FILES = (".gitattributes", "LICENSE", "README.md", "config.json", "generation_config.json", "merges.txt",
              "model.safetensors", "tokenizer.json", "tokenizer_config.json", "vocab.json")
VALUE_OPTIONS = ("--revision", "--include", "--exclude", "--repo-type", "--cache-dir", "--local-dir", "--token",
                 "--max-workers")
FLAGS = ("--force-download", "--dry-run", "--quiet")
PATTERNS = ("--include", "--exclude")
MOUNT = "/root/.cache/huggingface"


class Usage(Exception):
    pass


def _parse_typer(args):
    """hf: one value per option, repeatable patterns, every other word positional."""
    pos, opts = [], {"--include": [], "--exclude": []}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            name, eq, value = a.partition("=")
            if name in VALUE_OPTIONS:
                if not eq:
                    i += 1
                    if i >= len(args):
                        raise Usage("Option '%s' requires an argument." % name)
                    value = args[i]
                if name in PATTERNS:
                    opts[name].append(value)
                else:
                    opts[name] = value
            elif name in FLAGS and not eq:
                opts[name] = True
            else:
                raise Usage("No such option: %s" % name)
        else:
            pos.append(a)
        i += 1
    return pos, opts


def _parse_argparse(args):
    """huggingface-cli: a pattern option takes the words up to the next option, and the last one given wins."""
    pos, opts = [], {"--include": [], "--exclude": []}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            name, eq, value = a.partition("=")
            if name in PATTERNS:
                values = [value] if eq else []
                while not eq and i + 1 < len(args) and not args[i + 1].startswith("-"):
                    i += 1
                    values.append(args[i])
                opts[name] = values
            elif name in VALUE_OPTIONS:
                if not eq:
                    i += 1
                    if i >= len(args):
                        raise Usage("argument %s: expected one argument" % name)
                    value = args[i]
                opts[name] = value
            elif name in FLAGS and not eq:
                opts[name] = True
            else:
                raise Usage("unrecognized arguments: %s" % a)
        else:
            pos.append(a)
        i += 1
    return pos, opts


def _matches(name, patterns):
    return any(fnmatch.fnmatch(name, p + "*" if p.endswith("/") else p) for p in patterns)


def select(entry, args, files):
    """The files `<entry> download <args>` fetches from a repository holding `files`: (repo, revision, names, warning)."""
    pos, opts = (_parse_typer if entry == "hf" else _parse_argparse)(args)
    if not pos:
        raise Usage("Missing argument 'REPO_ID'.")
    repo, filenames = pos[0], pos[1:]
    warning = None
    if filenames:
        if opts["--include"] or opts["--exclude"]:
            warning = "Ignoring `--include` and `--exclude` since filenames have being explicitly set."
        if len(filenames) == 1:
            if filenames[0] not in files:
                raise LookupError("EntryNotFoundError: %s" % filenames[0])
            return repo, opts.get("--revision"), [filenames[0]], warning
        allow, ignore = filenames, []
    else:
        allow, ignore = opts["--include"], opts["--exclude"]
    names = [f for f in files if (not allow or _matches(f, allow)) and not _matches(f, ignore)]
    return repo, opts.get("--revision"), names, warning


def write(cache, repo, revision, names):
    """Each file as a blob with a snapshot link to it, as huggingface_hub lays them out."""
    top = os.path.join(cache, "hub", "models--" + repo.replace("/", "--"))
    for name in names:
        data = ("fake contents of %s\n" % name).encode("utf-8")
        blob = os.path.join(top, "blobs", hashlib.sha256(data).hexdigest())
        os.makedirs(os.path.dirname(blob), exist_ok=True)
        with open(blob, "wb") as f:
            f.write(data)
        link = os.path.join(top, "snapshots", revision or "main", name)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(os.path.relpath(blob, os.path.dirname(link)), link)


def from_docker(argv, files=QWEN_FILES):
    """Run the download a `docker run` argv asks for; returns the exit code (2 for a usage error, as click and argparse)."""
    entry = argv[argv.index("--entrypoint") + 1]
    mount = argv[argv.index("-v") + 1]
    host, _, inside = mount.rpartition(":")
    assert inside == MOUNT, mount
    args = argv[argv.index("download", argv.index("--entrypoint")) + 1:]
    try:
        repo, revision, names, warning = select(entry, args, files)
    except Usage as e:
        sys.stderr.write("Error: %s\n" % e)
        return 2
    except LookupError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    if warning:
        sys.stderr.write(warning + "\n")
    write(host, repo, revision, names)
    return 0
