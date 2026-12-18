# Executed only over the existing, authenticated Colab transport. No recursion.
import contextlib, json, os, stat, sys

def clean(root, paths):
    if not os.path.isabs(root) or os.path.normpath(root) != root or root == "/":
        raise ValueError("invalid model root")
    if len(set(paths)) != len(paths) or any(
        not item or any(p in {"", ".", ".."} or "\\" in p or ":" in p or not p.isprintable()
                        for p in item.split("/"))
        for item in paths
    ):
        raise ValueError("invalid model relative path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    targets = []
    with contextlib.ExitStack() as keep:
        def directory(path):
            fd = os.open("/", flags)
            try:
                for part in path.split("/")[1:]:
                    try:
                        child = os.open(part, flags, dir_fd=fd)
                    except FileNotFoundError:
                        os.close(fd)
                        return None
                    os.close(fd)
                    fd = child
            except BaseException:
                os.close(fd)
                raise
            return fd
        parents = {}
        for rel in paths:
            parent, name = os.path.split(root + "/" + rel)
            if parent not in parents:
                p = directory(parent)
                parents[parent] = p
                if p is not None:
                    keep.callback(os.close, p)
            fd = parents[parent]
            if fd is None:
                continue
            try:
                s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
                raise ValueError("not a regular weight or residual")
            targets.append((fd, name, s.st_dev, s.st_ino, s.st_size))
        count = size = 0
        for fd, name, device, ino, length in targets:
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or (s.st_dev, s.st_ino, s.st_size) != (device, ino, length):
                raise ValueError("target changed")
            os.unlink(name, dir_fd=fd)
            count += 1
            size += s.st_size
        return {"deletedFiles": count, "freedBytes": size}

if __name__ == "__main__":
    print(json.dumps(clean(sys.argv[1], json.loads(sys.argv[2]))))
