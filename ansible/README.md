# Ansible: развёртывание ИИ-платформы (ЗО КИИ, категория 3)

Проект создаёт виртуальные машины на VMware и разворачивает сервисы платформы
по волнам из регламента ([04_Регламент_развёртывания.docx](../04_Регламент_развёртывания.docx)).

## Состав

```
ansible/
├── ansible.cfg
├── requirements.yml
├── create-vms.yml          # создание 27 ВМ на VMware
├── site.yml                # развёртывание сервисов
├── inventories/prod/
│   ├── hosts.yml           # инвентарь: группы, адреса, роли
│   ├── vars/vcenter.yml    # параметры vCenter (пример)
│   └── vars/vms.yml        # параметры ВМ
└── roles/
    ├── common/             # базовая настройка любой ВМ
    ├── docker/             # контейнерный рантайм
    ├── postgres/           # primary + replica
    ├── minio/              # распределённое хранилище
    ├── qdrant/             # кластер поиска + коллекции
    ├── redis/
    ├── rabbitmq/
    ├── clickhouse/
    ├── monitoring/         # Prometheus, Alertmanager, Grafana, Loki
    ├── litellm/            # шлюз к моделям
    ├── langfuse/           # трейсы
    ├── webui/              # nginx + TLS
    ├── gitea/
    └── sandbox/            # изолированный раннер
```

## Порядок запуска

```bash
# 1. Зависимости
ansible-galaxy collection install -r requirements.yml

# 2. Секреты (один раз)
cp inventories/prod/vars/vault.example.yml inventories/prod/vars/vault.yml
# заполнить пароли, затем зашифровать:
ansible-vault encrypt inventories/prod/vars/vault.yml

# 3. Параметры vCenter и ВМ
$EDITOR inventories/prod/vars/vcenter.yml
$EDITOR inventories/prod/vars/vms.yml

# 4. Проверка синтаксиса и плана
ansible-playbook create-vms.yml --check --ask-vault-pass
ansible-playbook site.yml --syntax-check --ask-vault-pass

# 5. Создание ВМ (шаблон ОС должен содержать open-vm-tools)
ansible-playbook create-vms.yml --ask-vault-pass

# 6. Развёртывание по волнам
ansible-playbook site.yml --ask-vault-pass

# 7. Только одна волна
ansible-playbook site.yml --ask-vault-pass --tags data
ansible-playbook site.yml --ask-vault-pass --tags app
```

## Проверка перед запуском

Валидатор структуры (Python 3 + PyYAML):

```bash
python ../validate_ansible.py
```

Он проверяет: синтаксис всех YAML, синтаксис Jinja-шаблонов, наличие ролей,
групп в инвентаре, файлов в `templates/`/`files/` и обработчиков для `notify`.

Полная проверка синтаксиса Ansible — **на Linux-узле управления**:

```bash
ansible-playbook site.yml --syntax-check --ask-vault-pass
ansible-playbook create-vms.yml --syntax-check --ask-vault-pass
```

Ansible не поддерживает Windows в роли узла управления: запускайте с Linux
(в том числе из WSL), иначе CLI падает на `fcntl`.

## Теги волн

| Тег | Что разворачивается |
|---|---|
| `base` | Базовая настройка всех ВМ (common) |
| `runtime` | Docker |
| `data` | PostgreSQL, MinIO, Redis, RabbitMQ, ClickHouse |
| `search` | Qdrant |
| `app` | LiteLLM, Langfuse, Web UI |
| `ops` | Мониторинг |
| `dev` | Gitea, песочница |

## Что нужно заполнить перед запуском

1. **`inventories/prod/vars/vcenter.yml`** — адрес vCenter, учётная запись, датацентр, кластер, шаблон ОС, имена портгрупп.
2. **`inventories/prod/vars/vms.yml`** — при необходимости изменить CPU, RAM, диски.
3. **`inventories/prod/vars/vault.yml`** — пароли БД, MinIO, Redis, RabbitMQ, Grafana, ключ LiteLLM, секрет Langfuse.
4. **`inventories/prod/hosts.yml`** — IP-адреса, если план адресации отличается.

Пароли в `roles/*/defaults/main.yml` — заглушки `CHANGE_ME` для лаборатории.
В продуктивном контуре значения обязаны приходить из Vault, а не из defaults.

## Два этапа: сборка с интернетом → перенос в DMZ

### Этап A. Сборка в сети с интернетом

```bash
# 1. Коллекции и зависимости — на узле управления
ansible-galaxy collection install -r requirements.yml

# 2. Развёртывание с публичными образами
ansible-playbook site.yml \
  -e @inventories/prod/vars/images-online.yml \
  --ask-vault-pass

# 3. Зафиксировать фактические версии
docker image ls --digests

# 4. Перенести образы в Nexus
python3 scripts/push_images.py registry.ai.local

# 5. Подготовить коллекции для закрытого контура
bash scripts/vendor_collections.sh

# 6. Забрать состояние
tar czf state.tgz inventories/ roles/ scripts/ requirements.yml
```

### Этап B. Перенос в DMZ

1. В Nexus должны быть созданы: **docker hosted** репозиторий, **apt proxy** (кэш пакетов), при необходимости **pypi proxy**.
2. Nexus должен быть **доступен из DMZ** — либо стоять в DMZ, либо через узкое правило на межсетевом экране. Со стороны DMZ это единственный разрешённый внешний адрес.
3. Если адресация в DMZ совпадает с 10.34.x — менять в `hosts.yml` ничего не нужно, только перезапустить роли для перегенерации конфигов:

```bash
ansible-playbook site.yml --ask-vault-pass --tags base,app,ops
```

4. Проверить: вход по SSO, ответ модели, трейс в Langfuse, алерты в Grafana.

**Главная рекомендация:** сохраните ту же схему адресации 10.34.x в DMZ. Тогда перенос — это только перемещение ВМ между портгруппами, без правки инвентаря, конфигов и сертификатов. Смена подсетей — самая частая причина того, что «после переноса ничего не работает».

### Что ломается при переносе и как это закрыть

| Что | Почему | Как избежать |
|---|---|---|
| `apt update` | нет доступа к внешним репозиториям | завершить установку **до** переноса; для повторных прогонов `-e common_apt_update=false` |
| `docker pull` | образы по публичным именам | перетегировать в Nexus и использовать `group_vars/all.yml` без `images-online.yml` |
| `ansible-galaxy` | нет интернета на узле управления | `scripts/vendor_collections.sh` заранее, затем `ANSIBLE_COLLECTIONS_PATH` |
| IP в конфигах | новые адреса | все адреса берутся из инвентаря; повторный прогон ролей перегенерирует конфиги |
| Самоподписанный TLS | CN привязан к имени | перевыпустить сертификат под финальное имя или заменить на сертификат CA |
| Телеметрия | исходящие соединения наружу | отключена в Langfuse и Grafana; проверить остальные сервисы после переноса |
| Время | нет внешнего NTP | `ai-mgmt-01` работает локальным источником (уже настроено) |
| Keycloak | остаётся вне AI-сегмента | нужен маршрут из VLAN 340 до Keycloak и правило на межсетевом экране |

### Что переносить вместе с ВМ

- каталоги `/data` (Postgres, MinIO, Qdrant, ClickHouse, Grafana, Gitea) — если данные нужны;
- `inventories/prod/vars/vault.yml` и ключ Vault — отдельно от архива;
- сам Nexus: если он остаётся в связанном сегменте, DMZ должна иметь к нему доступ, иначе обновления и переустановка станут невозможны.

## Ограничения каркаса

Проект разворачивает и настраивает сервисы, но сознательно не реализует:

| Не реализовано | Почему | Что делать |
|---|---|---|
| Автоматический failover PostgreSQL | Требует Patroni/etcd или ручного решения | Реплика поднимается, promotion — по регламенту |
| TLS-сертификаты от внутреннего CA | Нужен ваш CA | `webui` выпускает самоподписанный; заменить на сертификаты Vault |
| LDAP/OIDC-интеграция Gitea и Grafana | Нужны реквизиты Keycloak-клиента | Включить после регистрации клиентов |
| Полная настройка gVisor | Бинарник `runsc` ставится из внутреннего зеркала | Указать источник в `roles/sandbox/defaults/main.yml` |
| Коннекторы 1С и СЭД | Нужны адреса и учётные записи систем | Реализуются отдельным проектом |
| Модели на GPU-хосте | Большие файлы, отдельный узел | `roles/gpu` не включён, llama-server ставится вручную по регламенту |

## Проверка после развёртывания

```bash
ansible-playbook site.yml --ask-vault-pass --tags data --check   # идемпотентность
ansible -i inventories/prod/hosts.yml all -m ping
```

Ожидаемый результат второго прогона `site.yml` — `changed=0` на всех узлах,
кроме первого запуска сервисов.
