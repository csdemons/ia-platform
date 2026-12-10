#!/usr/bin/env bash
set +x
set -euo pipefail

if [ "$(hostname -s)" != ai-orch-01 ] || [ "$(id -u)" -ne 0 ]; then
  printf 'Запусти на ai-orch-01 от root\n' >&2
  exit 1
fi

podman --version
printf '\nQuadlet и сеть\n'
systemctl show ia-orchestrator.service -p LoadState -p ActiveState -p SubState
podman ps --format '{{.Names}} {{.Ports}}'
podman network inspect ia-orch --format '{{json .Subnets}}' || :
printf '\nTCP 8002\n'
ss -ltn '( sport = :8002 )'

printf '\nЛокальные секреты Podman\n'
for name in ia-orch-postgres-password ia-orch-litellm-key; do
  if podman secret exists "$name"; then
    printf '%s: есть\n' "$name"
  else
    printf '%s: отсутствует\n' "$name"
  fi
done

printf '\nСертификаты CA\n'
for ca in "${ORCH_ACCEPTANCE_CA_FILE:-/etc/ia-orch-docs/ca.pem}" /root/ia-root-ca.pem; do
  if [ -s "$ca" ]; then
    stat -c '%a %n' "$ca"
  fi
done

ca=${ORCH_ACCEPTANCE_CA_FILE:-/etc/ia-orch-docs/ca.pem}
if [ ! -s "$ca" ]; then ca=/root/ia-root-ca.pem; fi
if [ ! -s "$ca" ]; then
  printf 'Корневой сертификат не найден\n' >&2
  exit 1
fi

gateway=${ORCH_ACCEPTANCE_GATEWAY_URL:-https://gateway.example}
pg_host=${ORCH_ACCEPTANCE_PG_HOST:-postgres.example}
qdrant_host=${ORCH_ACCEPTANCE_QDRANT_HOST:-qdrant.example}

printf '\nLiteLLM: модели, доступные текущему ключу\n'
if podman secret exists ia-orch-litellm-key; then
  key=$(podman secret inspect --showsecret --format '{{.SecretData}}' ia-orch-litellm-key)
  if ! printf 'Authorization: Bearer %s\n' "$key" |
    curl -fsS --noproxy '*' --connect-timeout 5 --max-time 10 --cacert "$ca" \
      --header @- \
      "${gateway%/}/v1/models" |
    python3 -c 'import json,sys; print("\n".join(sorted(x["id"] for x in json.load(sys.stdin)["data"])))'; then
    printf 'Не удалось прочитать список алиасов\n' >&2
  fi
  unset key
fi

printf '\nTLS PostgreSQL и Qdrant\n'
timeout 8s openssl s_client -brief -starttls postgres -connect "${pg_host}:5432" \
  -servername "$pg_host" -verify_hostname "$pg_host" \
  -verify_return_error -CAfile "$ca" </dev/null || :
timeout 8s openssl s_client -brief -connect "${qdrant_host}:6333" \
  -servername "$qdrant_host" -verify_hostname "$qdrant_host" \
  -verify_return_error -CAfile "$ca" </dev/null || :
