#!/usr/bin/env bash
# Готовит коллекции Ansible для установки в закрытом контуре.
# Запускать на узле управления, пока есть интернет.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

mkdir -p vendor/collections

echo "== Скачивание коллекций =="
ansible-galaxy collection download -r requirements.yml -p vendor/collections

echo "== Проверка =="
ls -1 vendor/collections | sed 's/^/  /'

echo
echo "Готово. В закрытом контуре установить так:"
echo "  ansible-galaxy collection install -r vendor/collections/requirements.yml -p ./collections"
echo "  export ANSIBLE_COLLECTIONS_PATH=\$PWD/collections"
