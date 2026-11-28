"""Проверка структуры Ansible-проекта без запуска playbook.

1. Все YAML-файлы должны разбираться парсером.
2. Каждая роль из site.yml должна существовать и иметь tasks/main.yml.
3. Каждая группа хостов из site.yml должна быть в инвентаре.
4. В YAML не должно быть табуляций.
"""

import os
import sys

try:
    import yaml
except ImportError:
    print("PyYAML не найден: проверка невозможна")
    sys.exit(2)

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ansible")
YAML_EXT = (".yml", ".yaml")
SKIP_DIRS = {"templates", "files"}

errors = []
checked = 0


def walk_yaml(root):
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name.endswith(YAML_EXT):
                yield os.path.join(current, name)


for path in walk_yaml(BASE):
    with open(path, encoding="utf-8") as handle:
        content = handle.read()
    checked += 1
    if "\t" in content:
        errors.append(f"{path}: табуляция в YAML")
    try:
        yaml.safe_load(content)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{path}: {exc}")

site_path = os.path.join(BASE, "site.yml")
with open(site_path, encoding="utf-8") as handle:
    site = yaml.safe_load(handle)

inventory_path = os.path.join(BASE, "inventories", "prod", "hosts.yml")
with open(inventory_path, encoding="utf-8") as handle:
    inventory = yaml.safe_load(handle)

all_block = inventory.get("all", {})
groups = set(all_block.get("children", {}).keys())
for child in all_block.get("children", {}).values():
    groups.update((child or {}).get("hosts", {}).keys())

for play in site:
    host_pattern = str(play.get("hosts", ""))
    base_group = host_pattern.split(":")[0]
    if base_group not in ("all", "localhost") and base_group not in groups:
        errors.append(f"site.yml: группа '{base_group}' отсутствует в инвентаре")
    for role in play.get("roles", []):
        role_dir = os.path.join(BASE, "roles", role)
        if not os.path.isdir(role_dir):
            errors.append(f"site.yml: нет каталога роли '{role}'")
        elif not os.path.isfile(os.path.join(role_dir, "tasks", "main.yml")):
            errors.append(f"site.yml: у роли '{role}' нет tasks/main.yml")

# Инвентарь против описания ВМ
vms_path = os.path.join(BASE, "inventories", "prod", "vars", "vms.yml")
with open(vms_path, encoding="utf-8") as handle:
    vms = yaml.safe_load(handle)["vms"]

hosts = set()
for child in all_block.get("children", {}).values():
    hosts.update((child or {}).get("hosts", {}).keys())

vm_names = {vm["name"] for vm in vms}
missing = sorted(vm_names - hosts)
if missing:
    errors.append(f"ВМ есть в vms.yml, но нет в инвентаре: {', '.join(missing)}")

extra = sorted(h for h in hosts - vm_names if not h.startswith("ai-gpu"))
if extra:
    errors.append(f"Хосты в инвентаре без описания ВМ: {', '.join(extra)}")

print(f"Проверено YAML-файлов: {checked}")
print(f"ВМ в vms.yml: {len(vm_names)}, хостов в инвентаре: {len(hosts)}")

# Ссылки на шаблоны, файлы и обработчики внутри ролей
import re  # noqa: E402

roles_dir = os.path.join(BASE, "roles")
for role in sorted(os.listdir(roles_dir)):
    role_dir = os.path.join(roles_dir, role)
    tasks_file = os.path.join(role_dir, "tasks", "main.yml")
    if not os.path.isfile(tasks_file):
        continue
    with open(tasks_file, encoding="utf-8") as handle:
        tasks_text = handle.read()

    for src in re.findall(r"^\s+src:\s*(\S+)\s*$", tasks_text, re.MULTILINE):
        if src.startswith("{{") or src.startswith("/"):
            continue
        candidates = [
            os.path.join(role_dir, "templates", src),
            os.path.join(role_dir, "files", src),
        ]
        if not any(os.path.isfile(c) for c in candidates):
            errors.append(f"{role}: не найден файл '{src}' в templates/ или files/")

    handler_names = set()
    handlers_file = os.path.join(role_dir, "handlers", "main.yml")
    if os.path.isfile(handlers_file):
        with open(handlers_file, encoding="utf-8") as handle:
            handler_names = set(
                re.findall(r"^- name:\s*(.+)$", handle.read(), re.MULTILINE)
            )
    for notified in re.findall(r"^\s+notify:\s*(.+)$", tasks_text, re.MULTILINE):
        if notified.strip() not in {n.strip() for n in handler_names}:
            errors.append(f"{role}: notify '{notified.strip()}' без обработчика")

# Синтаксис Jinja-шаблонов
try:
    from jinja2 import Environment

    env = Environment()
    templates = 0
    for current, _dirs, files in os.walk(BASE):
        for name in files:
            if name.endswith(".j2"):
                templates += 1
                tpl_path = os.path.join(current, name)
                with open(tpl_path, encoding="utf-8") as handle:
                    source = handle.read()
                try:
                    env.parse(source)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{tpl_path}: Jinja: {exc}")
    print(f"Проверено Jinja-шаблонов: {templates}")
except ImportError:
    print("jinja2 не найден: синтаксис шаблонов не проверен")

if errors:
    print("\nОШИБКИ:")
    for item in errors:
        print(f"  - {item}")
    sys.exit(1)

print("\nOK: структура корректна")
