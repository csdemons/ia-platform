#!/usr/bin/env python3
"""Переносит образы с публичных реестров во внутренний Nexus.

Использование:
    python3 scripts/push_images.py [registry] [path-to-images-online.yml]

По умолчанию registry = registry.ai.local.
Нужен skopeo (предпочтительно) либо docker.
"""

import shutil
import subprocess
import sys

try:
    import yaml
except ImportError:
    sys.exit("Нужен PyYAML: pip install pyyaml")


def has(command):
    return shutil.which(command) is not None


def push_with_skopeo(source, target):
    subprocess.run(
        ["skopeo", "copy", "--all", f"docker://{source}", f"docker://{target}"],
        check=True,
    )


def push_with_docker(source, target):
    subprocess.run(["docker", "pull", source], check=True)
    subprocess.run(["docker", "tag", source, target], check=True)
    subprocess.run(["docker", "push", target], check=True)


def main():
    registry = sys.argv[1] if len(sys.argv) > 1 else "registry.ai.local"
    path = sys.argv[2] if len(sys.argv) > 2 else "inventories/prod/vars/images-online.yml"

    with open(path, encoding="utf-8") as handle:
        images = yaml.safe_load(handle)["images"]

    tool = push_with_skopeo if has("skopeo") else push_with_docker
    if tool is push_with_docker and not has("docker"):
        sys.exit("Не найден ни skopeo, ни docker")

    failures = []
    for name, reference in images.items():
        target = f"{registry}/{reference}"
        print(f"[{name}] {reference} -> {target}")
        try:
            tool(reference, target)
        except subprocess.CalledProcessError as exc:
            failures.append((name, exc.returncode))
            print(f"  ОШИБКА (код {exc.returncode})")

    if failures:
        print("\nНе перенесены:")
        for name, code in failures:
            print(f"  - {name} (код {code})")
        sys.exit(1)

    print(f"\nГотово: {len(images)} образов в {registry}")
    print("Теперь можно убрать -e @images-online.yml и работать через Nexus.")


if __name__ == "__main__":
    main()
