# ИИ-платформа для ЗО КИИ (категория 3)

Проект внедрения корпоративной ИИ-платформы в закрытом контуре: архитектура,
план, соответствие приказу ФСТЭК №239 и готовый Ansible-проект развёртывания.

## Документы

| Документ | Назначение |
|---|---|
| [01_Архитектура_ИИ-платформы.docx](01_Архитектура_ИИ-платформы.docx) | Целевая архитектура: принципы, слои, контракты, модель данных, потоки, безопасность, ADR |
| [02_План_внедрения_ИИ-платформы.docx](02_План_внедрения_ИИ-платформы.docx) | 8 этапов на 24 недели, календарь, роли, метрики, риски, точки G0–G4 |
| [03_Матрица_мер_ФСТЭК_239.docx](03_Матрица_мер_ФСТЭК_239.docx) | 20 групп мер №239 для категории 3, ИИ-специфика по БДУ, доказательная база |
| [04_Регламент_развёртывания.docx](04_Регламент_развёртывания.docx) | Порядок развёртывания по волнам, состав ВМ, настройки сервисов, бэкапы |

Исходники документов в Markdown: `ai-platform-architecture.md`,
`ai-platform-plan.md`, `kii-239-matrix.md`, `deployment-runbook.md`.
Сборка Word: `python build_docx.py` (нужен python-docx).

## Ansible

Каталог [ansible/](ansible/README.md) — создание 27 ВМ на VMware и развёртывание
сервисов по волнам.

```bash
cd ansible
ansible-galaxy collection install -r requirements.yml
cp inventories/prod/vars/vault.example.yml inventories/prod/vars/vault.yml
ansible-vault encrypt inventories/prod/vars/vault.yml
ansible-playbook create-vms.yml --ask-vault-pass
ansible-playbook site.yml --ask-vault-pass
```

Для сборки в сети с интернетом:

```bash
ansible-playbook site.yml -e @inventories/prod/vars/images-online.yml --ask-vault-pass
python3 scripts/push_images.py registry.ai.local
bash scripts/vendor_collections.sh
```

## Проверка

```bash
python validate_ansible.py          # структура, YAML, Jinja, ссылки
ansible-playbook site.yml --syntax-check --ask-vault-pass   # на Linux
```

## Важно

- Секреты хранятся в `ansible/inventories/prod/vars/vault.yml`, файл исключён из Git.
- Публичный репозиторий предназначен для шаблонов и обезличенных результатов. Адреса площадки и операторские данные хранятся в закрытом контуре.
- Пароли `CHANGE_ME` в `defaults` ролей — только для лаборатории.

## Статус

Версия 1.0. Открытые вопросы перечислены в разделе 14 архитектуры.


## Состояние пилота

На 8 декабря 2026 года базовые инфраструктурные сервисы развёрнуты. Проверен чат с локальной моделью в браузере.

На 10 декабря 2026 года оркестратор документов 0.1.1 прошёл сквозную приёмку
с Qwen4 через `POST /v1/docs`. Проверены поиск по регламенту, отказ
`no_source`, точные цитаты и резерв Qwen3.6. См.
[API и исходники](orchestrator/README.md) и
[развёртывание и результаты приёмки](orchestrator/deploy/pilot.md).

Остаются запуск `docs-heavy`, сохранение настроек после перезагрузки GPU-узла
и проверка многопользовательской нагрузки.
