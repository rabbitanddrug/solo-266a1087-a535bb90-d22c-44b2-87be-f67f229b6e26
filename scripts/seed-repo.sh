#!/bin/sh
# One-shot initializer: create a small demo repository in /repo if none exists.
# Bind-mounting a real repository over /repo makes this a no-op.
set -eu

if git -C /repo rev-parse --git-dir >/dev/null 2>&1; then
  echo "seed: /repo already is a git repository, nothing to do"
  exit 0
fi

export GIT_AUTHOR_NAME="Seed" GIT_AUTHOR_EMAIL="seed@example.com"
export GIT_COMMITTER_NAME="Seed" GIT_COMMITTER_EMAIL="seed@example.com"

mkdir -p /repo
cd /repo
git init -q -b main
echo "# demo project" > README.md
mkdir -p src
printf 'def add(a, b):\n    return a + b\n' > src/calc.py
git add .
git commit -qm "initial commit"

git checkout -q -b feature/multiply
printf 'def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n' > src/calc.py
git add .
git commit -qm "add mul()"

git checkout -q main
git checkout -q -b feature/greet
printf 'def greet(name):\n    return f"hello {name}"\n' > src/greet.py
git add .
git commit -qm "add greet()"

git checkout -q main
echo "seed: demo repository ready"
git log --oneline --all
