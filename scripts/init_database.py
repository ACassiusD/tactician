from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactician.db import connect, initialize  # noqa: E402


def main():
    with connect() as connection:
        initialize(connection)
        backend = connection.backend
    print(f"Tactician {backend} schema is ready.")


if __name__ == "__main__":
    main()
