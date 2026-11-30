"""Count lines in a text file with a configurable output label."""
import json
from pathlib import Path
import sys


def count_lines(text):
    return len(text.splitlines())


def main():
    label = json.loads(Path(__file__).with_name("settings.json").read_text())["label"]
    text = Path(sys.argv[1]).read_text()
    print(f"{count_lines(text)} {label}")


if __name__ == "__main__":
    main()
