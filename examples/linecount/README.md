# linecount

A tiny public example used in the ccxp demo. It prints how many lines a text file has, with a label read from `settings.json`.

## Install into a clean directory and run

Run from the repository root. This copies the two program files into a fresh temp directory, then runs the command from a different working directory, the way a clean CI job would.

```sh
SRC="$PWD/examples/linecount"
APP="$(mktemp -d)/linecount"
mkdir -p "$APP"
cp "$SRC/linecount.py" "$SRC/settings.json" "$APP/"
printf 'first\nsecond' > "$APP/no-trailing-newline.txt"

(
  cd "$(mktemp -d)" || exit 1
  python3 -B "$APP/linecount.py" "$SRC/sample.txt"
  python3 -B "$APP/linecount.py" "$APP/no-trailing-newline.txt"
)
```

Expected output:

```text
2 lines
2 lines
```

## Run the tests

```sh
cd examples/linecount
python3 -B -m unittest -v
```
