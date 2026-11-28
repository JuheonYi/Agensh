"""Cache official cleanroom seed assets; never share a writable agent checkout."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

if __package__:
    from . import pbench_submission
else:
    import pbench_submission


SUDO = ("sudo", "-n")
REFERENCE_UID = 0


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seed_digest(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"Invalid seed directory: {directory}")
    rows = []
    for path in sorted(directory.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            value = os.readlink(path)
        elif stat.S_ISREG(mode):
            value = digest(path)
        elif stat.S_ISDIR(mode):
            value = ""
        else:
            raise ValueError(f"Unexpected seed file type: {path}")
        rows.append((str(path.relative_to(directory)), mode, value))
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def reference_stat(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o111 or s.st_uid != REFERENCE_UID:
        raise ValueError(f"Reference is not a protected execute-only file: {path}")
    return s


def share(source, dest):
    """Publish a standalone reference file. A run/archive never depends on a cache symlink."""
    s = reference_stat(source)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_symlink() and dest.exists() and dest.samefile(source):
        return
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        target = Path(tmp) / "executable"
        # Linux protected_hardlinks requires the owner or privilege for this inode.
        cmd = ["ln"] if s.st_dev == dest.parent.stat().st_dev else ["cp", "-p"]
        subprocess.run([*SUDO, *cmd, "--", source, target], check=True)
        reference_stat(target)
        target.replace(dest)


def stage(cache, image, image_id, output):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Expected an immutable Docker image ID")
    version = hashlib.sha256((digest(Path(__file__)) + digest(Path(pbench_submission.__file__))).encode()).hexdigest()
    key = hashlib.sha256(f"{image_id}:{version}".encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    entry = cache / key
    with (cache / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hit = entry.exists()
        if not hit:
            with tempfile.TemporaryDirectory(dir=cache) as temp:
                build = Path(temp) / "entry"
                binary = build / "executable"
                pbench_submission.seed_from_image(image_id, build / "seed", binary)
                s = binary.lstat()
                if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or not s.st_size:
                    raise ValueError("Expected one nonempty reference binary outside the seed tree")
                binary.chmod(0o400)
                meta = dict(image_id=image_id, extractor_sha256=version, seed_sha256=seed_digest(build / "seed"),
                            executable_sha256=digest(binary), executable_bytes=s.st_size, mtime_ns=s.st_mtime_ns)
                binary.chmod(0o111)
                owner = "0:0" if REFERENCE_UID == 0 else str(REFERENCE_UID)
                subprocess.run([*SUDO, "chown", "-h", owner, "--", binary], check=True)
                reference_stat(binary)
                (build / "manifest.json").write_text(json.dumps(meta, indent=2) + "\n")
                build.rename(entry)  # No partially extracted entry is ever visible.
        meta = json.loads((entry / "manifest.json").read_text())
        s = reference_stat(entry / "executable")
        if (meta["image_id"] != image_id or meta["extractor_sha256"] != version
                or meta["executable_bytes"] != s.st_size or meta["mtime_ns"] != s.st_mtime_ns
                or meta["seed_sha256"] != seed_digest(entry / "seed")):
            raise ValueError(f"Seed cache integrity mismatch; refusing to use {entry}")
    seed = output / "_seed"
    shutil.copytree(entry / "seed", seed, symlinks=True)  # independent, writable input for this run
    share(entry / "executable", output / "bin/executable")
    (output / "reference.json").write_text(json.dumps({
        "image": image, **{k: meta[k] for k in ("image_id", "executable_sha256", "executable_bytes")},
        "seed_cache_key": key,
    }, indent=2) + "\n")
    (output / ".seed_path").write_text(str(seed.resolve()) + "\n")
    print(f"[seed] cache {'hit' if hit else 'miss'}: {key}", flush=True)
    return hit


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="op", required=True)
    use = sub.add_parser("stage")
    use.add_argument("cache", type=Path)
    use.add_argument("image")
    use.add_argument("image_id")
    use.add_argument("output", type=Path)
    link = sub.add_parser("share")
    link.add_argument("source", type=Path)
    link.add_argument("dest", type=Path)
    args = parser.parse_args()
    if args.op == "stage":
        stage(args.cache, args.image, args.image_id, args.output)
    else:
        share(args.source, args.dest)
