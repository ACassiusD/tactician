import argparse
import subprocess


def git(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git {' '.join(arguments)} failed: {detail}")
    return result


def publish(remote: str = "origin", branch: str = "main", retries: int = 3) -> bool:
    git("add", "--", "data/")
    staged = git("diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        print("No transcript changes")
        return False
    if staged.returncode != 1:
        raise RuntimeError("Could not determine whether transcript cache changed")

    git("commit", "-m", "Update Wasian VOD transcripts")
    upstream = f"{remote}/{branch}"
    for attempt in range(1, retries + 1):
        git("fetch", remote, branch)
        # During a rebase, "theirs" is the cache commit being replayed. It is
        # the newer acquisition result and should win only overlapping data-file
        # conflicts; current upstream code and unrelated files remain intact.
        git("rebase", "-X", "theirs", upstream)
        pushed = git("push", remote, f"HEAD:{branch}", check=False)
        if pushed.returncode == 0:
            print(f"Published transcript cache to {upstream}")
            return True
        if attempt < retries:
            print(f"Push raced with an updated {upstream}; retrying ({attempt}/{retries})")

    detail = pushed.stderr.strip() or pushed.stdout.strip()
    raise RuntimeError(f"Could not publish transcript cache after {retries} attempts: {detail}")


def arguments():
    parser = argparse.ArgumentParser(description="Safely publish generated research cache files")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--retries", type=int, default=3)
    return parser.parse_args()


def main() -> None:
    args = arguments()
    if args.retries < 1:
        raise SystemExit("--retries must be at least 1")
    publish(remote=args.remote, branch=args.branch, retries=args.retries)


if __name__ == "__main__":
    main()
