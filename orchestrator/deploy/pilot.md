# Приёмка оркестратора документов с Qwen4

Пилот проверен 10 декабря 2026 года. Клиент отправляет вопрос в опубликованный
на loopback `/v1/docs`. Оркестратор получает эмбеддинг через LiteLLM, читает
доступные чанки Qdrant и генерирует структурированный ответ. PostgreSQL хранит
состояние графа и журнал этапов. Клиенту возвращаются исходные цитаты, страница
и диапазон символов [start, end).

| Алиас | Проверенная реализация | Состояние |
|---|---|---|
| `docs-default` | Qwen4-35B-A3B Q4_K_M через llama.cpp и два уровня LiteLLM | Принят на реальном DOCX |
| `qwen-local` | Qwen3.6-35B-A3B через Ollama | Подтверждён резервный маршрут |
| `docs-embedding` | Qwen3-Embedding-0.6B Q8_0 GGUF, 1024 компоненты | Проверены индексация и поиск |
| `docs-heavy` | Qwen3-235B-A22B-Thinking-2507 Q4_K_M | Веса проверены по SHA-256, инференс не проверялся |

## Базовые сервисы пилота

| Компонент | Подтверждённая проверка |
|---|---|
| APT-зеркало Astra Linux | Проверены подписи основных и расширенных репозиториев. Экспорт закрытого ключа зеркала остаётся открытой задачей |
| OCI Registry | У издателя проверены аутентификация, pull и push через TLS |
| Vault | Служебные записи и отдельные TLS-резервы сохранены. Снимок Raft скопирован на узел управления, контрольная сумма совпала. Восстановление из снимка не проверялось |
| PostgreSQL | Подключение служебной роли оркестратора прошло с `sslmode=verify-full`. На основном узле TLS включён, резервный узел наблюдался в режиме standby |
| RabbitMQ и Valkey | Для RabbitMQ проверены AMQPS и права служебной роли в выделенном vhost. Для Valkey подтверждены пути TLS-конфигурации |
| Qdrant | Три голосующих участника, один лидер. Запись и чтение пробной точки подтверждены на всех трёх репликах |
| Open WebUI и модельный шлюз | Проверены HTTPS, отдельные ключи и генерация через алиасы `deepseek-local` и `qwen-local` |
| Первый сценарий оркестрации | Пилотный `POST /v1/chat` вернул ответ модели через шлюз. Сценарий документов проверяется отдельно через `POST /v1/docs` |

## Развёртывание

1. На GPU-узле распаковать сервер llama.cpp **b13007, CUDA 12.8 x64** и
   совместимый CUDA runtime в один каталог. Проверить SHA-256 архивов по
   [релизу](https://github.com/ggml-org/llama.cpp/releases/tag/b13007), затем
   выполнить `llama-server --version` и `llama-server --list-devices`.
   [Qwen4 GGUF](https://huggingface.co/ggml-org/Qwen4-35B-A3B-GGUF) состоит из
   трёх частей. Проверить все части по опубликованным SHA-256 и оставить рядом.
   В пилоте выбрана одна A100 80 ГБ, контекст 8192, один слот. Перед запуском
   освободить VRAM от модели, занимающей обе карты. Рабочий запуск с прогревом
   занял около 72 секунд. Сначала проверить на loopback, затем привязать к
   адресу DMZ GPU-узла после установки правила доступа.

   ```bash
   CUDA_VISIBLE_DEVICES="$GPU_UUID" LD_LIBRARY_PATH="$LLAMA_DIR" \
     "$LLAMA_DIR/llama-server" \
     --model "$MODEL_DIR/Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf" \
     --host "$LLAMA_BIND_ADDRESS" --port 8081 --alias qwen4-docs \
     --gpu-layers all --ctx-size 8192 --parallel 1 --no-warmup
   ```

2. На GPU-узле ограничить TCP/8081 исходным адресом DMZ-прокси. С этого
   адреса дождаться `GET http://<gpu-dmz-address>:8081/health` → HTTP 200.
   В TLS-виртуальном хосте Nginx опубликовать только точный маршрут
   `/ia-qwen4/v1/chat/completions`. Разрешить адрес основного LiteLLM и
   требовать Bearer-токен. Передавать запрос на `/v1/chat/completions`
   GPU-узла, очистив заголовок Authorization. Буферизацию отключить, тайм-аут
   чтения выставить 240 секунд. Проверить конфигурацию через `nginx -t`,
   перезагрузить Nginx и подтвердить HTTP 401 без токена и JSON Schema с токеном.
3. В основном LiteLLM зарегистрировать `docs-default` и `docs-embedding`.
   В следующем примере домен DMZ-прокси нужно заменить на свой. Секрет
   передаётся локальной средой сервиса из штатного хранилища.

   ```yaml
   model_list:
     - model_name: docs-default
       litellm_params:
         model: openai/qwen4-docs
         api_base: https://inference.example/ia-qwen4/v1
         api_key: os.environ/OLLAMA_PROXY_TOKEN
       model_info:
         id: gateway-qwen4-docs
         mode: chat
     - model_name: docs-embedding
       litellm_params:
         model: openai/qwen3-embed
         api_base: https://inference.example/ia-embedding/v1
         api_key: os.environ/OLLAMA_PROXY_TOKEN
       model_info:
         mode: embedding
   ```

   Для сервиса эмбеддингов проверен отдельный экземпляр llama.cpp с
   `--embeddings --pooling last -c 1024 -np 1 -b 256 -ub 256`.
   HTTPS-маршрут эмбеддингов публикует только `/ia-embedding/v1/embeddings`.
4. Подготовить PostgreSQL с TLS `verify-full` и выделенной схемой
   `ia_docs`. Служебной роли разрешить подключение в `pg_hba.conf` до
   общих правил `reject`. В acceptance-поде настроить область поиска
   `acceptance / docs-pilot`, `ORCH_MIN_SCORE=0.5`,
   `ORCH_MIN_MARGIN=0.05`, `ORCH_OUTPUT_TOKENS=4096`,
   `ORCH_UPSTREAM_TIMEOUT=210`. Привязка опубликованного API —
   `127.0.0.1:8002`. В тестовом LiteLLM оставить один fallback
   `docs-default → qwen-local`; тайм-аут деплоймента Qwen4 — **120 секунд**.
5. Для скриптов укажите локальные `ORCH_ACCEPTANCE_GATEWAY_URL` (HTTPS без
   `/v1`), `ORCH_ACCEPTANCE_QDRANT_URL` (HTTPS с портом), при необходимости
   `ORCH_ACCEPTANCE_CA_FILE`, `ORCH_ACCEPTANCE_GATEWAY_RESOLVE` и
   `ORCH_ACCEPTANCE_QDRANT_RESOLVE` (формат curl `host:port:address`).
   Для preflight через OpenSSL используйте
   `ORCH_ACCEPTANCE_PG_HOST` и `ORCH_ACCEPTANCE_QDRANT_HOST`
   с именами из сертификатов.
6. Зарегистрировать локальные Podman secrets. Для скриптов нужны
   `ia-orch-docs-qdrant-key`, `ia-orch-docs-rag-upstream` с правами на
   `docs-embedding` и `qwen-local`, и `ia-orch-docs-qwen4-upstream`,
   ограниченный `docs-default`. Для первоначального теста резервного
   деплоймента использовался отдельный ключ только для `qwen-local`.
   Виртуальные ключи приёмки выдавались на 24 часа. Значения хранятся вне Git.
7. Подготовить тестовую коллекцию `ia_docs_rag_acceptance`. Из корня
   репозитория запустить на сервере оркестратора, передав локальный путь
   к проверяемому регламенту.

   ```bash
   python3 orchestrator/deploy/index_rag_acceptance.py "$DOCX"
   python3 orchestrator/deploy/index_rag_acceptance.py "$DOCX" --compare-only
   ```

   Индекс содержит 15 фрагментов, метрика Cosine. Скрипт проверяет SHA-256
   версии регламента. При первичном запуске RAG на уже работающем тестовом
   поде запустить `apply_published_rag.py "$DOCX"`. Скрипт ожидает
   `ia-docs-acceptance`, контейнеры `ia-docs-test-litellm` и
   `ia-orch-docs` и исходный тестовый прокси с уже настроенным Qwen3.6.
8. Для пересборки поверх установленного образа укажите закреплённый тег
   или digest предыдущего образа в `ORCH_ACCEPTANCE_BASE_IMAGE`.
   Проверьте, что этот образ есть локально. Скрипт продвижения читает
   текущие параметры запуска через Podman. Он готовит оба контейнера до
   остановки, повторяет приёмку и восстанавливает прежние при сбое.

   ```bash
   export ORCH_ACCEPTANCE_BASE_IMAGE='<pinned-local-base-image>'
   image=localhost/ia/orchestrator-docs:0.1.1
   podman build --pull=never --network=none \
     --build-arg "ORCH_BASE_IMAGE=$ORCH_ACCEPTANCE_BASE_IMAGE" \
     -f orchestrator/deploy/Containerfile.offline -t "$image" .
   python3 orchestrator/deploy/apply_qwen4_primary.py "$DOCX" --orch-image "$image"
   python3 orchestrator/deploy/check_published_rag.py --verify "$DOCX" \
     --expected-deployment acceptance-qwen4
   ```

   Для сборки с нуля используйте `orchestrator/Containerfile` и
   `orchestrator/requirements.txt`. Базовый образ для офлайн-сборки должен
   уже содержать эти зависимости.

## Бюджет контекста

В пилоте явно задаётся `ORCH_DEFAULT_CONTEXT_TOKENS=8192`.
`ORCH_RESERVE_CONTEXT_TOKENS` задаётся по полю `context_length` раннера
`qwen3.6:35b` в ответе Ollama `GET /api/ps` после запроса через `qwen-local`.
Параметр модели из каталога и окно, запрошенное только для отдельного теста,
для этой проверки не подходят. Если раннер ещё не загружен, выполните короткий
запрос через резервный алиас и повторите проверку, пока модель в памяти.

Обновить лимиты на работающем приёмочном поде можно через
`apply_context_budget.py "$DOCX" --reserve-context "$MEASURED_CONTEXT"`.
Команда заменяет только контейнер оркестратора и сохраняет старый для отката.
Она проверяет через опубликованный API инициализацию, цитаты и фактический
деплоймент Qwen4. Если окно резерва не вмещает действующий лимит вывода и запас
512 токенов, настройки не применяются.

Конфигурация, применённая на пилоте 11 декабря 2026 года:

```dotenv
ORCH_DEFAULT_CONTEXT_TOKENS=8192
ORCH_RESERVE_CONTEXT_TOKENS=262144
ORCH_OUTPUT_TOKENS=4096
```

Qwen3.6 показала `context_length=262144` в Ollama после запроса через
`qwen-local`. Измерение подтверждает настройку раннера; нагрузочный тест
на полном окне не проводился. Фактический входной бюджет `docs-default`
составляет 3584 токена: `min(8192, 262144) - 4096 - 512`. Он включает
инструкции, вопрос и фрагменты источников.

### Повторная приёмка после изменения контекста

11 декабря 2026 года опубликованный `POST /v1/docs` вернул `mode=rag`,
`alias=docs-default` и `X-IA-LLM-Deployments: acceptance-qwen4`.
ID запуска — `fe35b713-7651-444a-b34a-889d887c2cc9`.

- Три цитаты из §12.4, страница 10, совпали с исходным DOCX по диапазонам
  [0, 37), [38, 108) и [109, 146).
- Два контрольных запроса вернули `no_source`.
- Контейнер до изменения лимитов оставлен остановленным для отката.

## Результаты и состояние пилота

- Положительная приёмка по §12.4, страница 10, запуск
  `794fe473-2867-4993-a831-38aae2c53394`. Опубликованный `/v1/docs`
  вернул `mode=rag`, `alias=docs-default` и заголовок
  `X-IA-LLM-Deployments: acceptance-qwen4`.
- Цитаты из DOCX дословно совпали по диапазонам [0, 108) и [109, 146).
  Отдельный повтор с уточнённой инструкцией Qwen4 прошёл 3 из 3 раз.
- Два контрольных вопроса вернули `no_source`. Вопрос по §9 остаётся
  ниже порога 0.5. В сравнении трёх запросов обычный поиск и вариант
  с `Instruct` нашли по два нужных раздела в топ-3. Префикс ухудшил
  позицию §9, поэтому пилот использует обычный запрос.
- Старая конфигурация тестового LiteLLM обрывала запрос по документу
  с HTTP 408 за 3,2 секунды. Основной шлюз завершил тот же запрос за
  11,4 секунды. Тайм-аут 120 секунд для Qwen4 устранил переход на
  Qwen3.6 в итоговой приёмке.
- На сервере оставлены остановленные контейнеры для отката. Используйте
  индивидуальный запуск контейнеров, пока резервные экземпляры находятся
  в том же поде. Пилотные unit llama.cpp и правило nft были временными.
  Перед перезагрузкой GPU-узла их нужно перевести в постоянную конфигурацию.
  Подключение `docs-heavy`, запуск после перезагрузки и многопользовательская
  нагрузка в этой приёмке не проверялись.
