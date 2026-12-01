#!/usr/bin/env bash
set -euo pipefail

backend="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
frontend="$(cd -- "${1:-$backend/../rubrica-front}" && pwd -P)"
backend_commit="$(git -C "$backend" rev-parse HEAD)"
frontend_commit="$(git -C "$frontend" rev-parse HEAD)"
export TZ=UTC

error() { printf '[erro] %s\n' "$*" >&2; exit 1; }

approved_count() {
  awk -v suite="$1:" '
    $1 == "[ok]" && $2 == suite && $3 ~ /^[1-9][0-9]*$/ && $4 == "testes" && $5 == "aprovados" {
      total = $3
      matches++
    }
    END { if (matches != 1) exit 1; print total }
  ' "$2"
}

scratch="$(mktemp -d /tmp/rubrica-staging-qa.XXXXXX)"
run_id="$(date -u +%Y%m%dT%H%M%S | tr A-Z a-z)-$$"
tools_image="rubrica-qa-staging:$run_id"
postgres_id=''
redis_id=''
cleanup() {
  if [[ -n "$redis_id" ]]; then docker container rm -f -v "$redis_id" >/dev/null 2>&1 || true; fi
  if [[ -n "$postgres_id" ]]; then docker container rm -f -v "$postgres_id" >/dev/null 2>&1 || true; fi
  docker image rm "$tools_image" >/dev/null 2>&1 || true
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -- "$scratch/rubrica-back" "$scratch/rubrica-front"
git -C "$backend" archive "$backend_commit" | tar -xf - -C "$scratch/rubrica-back"
git -C "$frontend" archive "$frontend_commit" | tar -xf - -C "$scratch/rubrica-front"

printf '\n[qa] Backend %s em PostgreSQL e Redis descartáveis\n' "${backend_commit:0:7}"
make -C "$scratch/rubrica-back" LOCAL_ENV_FILE=/dev/null   STAGING_TOOLS_IMAGE="$tools_image" staging-tools-build

postgres_id="$(docker run --rm -d --network none --name "rubrica-qa-pg-$run_id"   -e TZ=UTC -e POSTGRES_USER=rubrica -e POSTGRES_PASSWORD=rubrica   postgres:16-alpine -c listen_addresses=127.0.0.1)"
redis_id="$(docker run --rm -d --network "container:$postgres_id" --name "rubrica-qa-redis-$run_id"   -e TZ=UTC redis:7-alpine redis-server --bind 127.0.0.1 --save '' --appendonly no)"

for attempt in {1..60}; do
  if docker exec "$postgres_id" pg_isready -q -h 127.0.0.1 -p 5432 -U rubrica     && docker exec "$redis_id" redis-cli ping 2>/dev/null | grep -qx PONG; then
    break
  fi
  [[ "$attempt" != 60 ]] || error "PostgreSQL ou Redis de QA não ficou pronto."
  sleep 1
done

for database in rubrica_auth rubrica_core rubrica_eventing rubrica_notification rubrica_observability; do
  docker exec -e PGPASSWORD=rubrica "$postgres_id" createdb -h 127.0.0.1 -U rubrica "$database"
done

docker run --rm --network "container:$postgres_id"   --mount "type=bind,src=$scratch/rubrica-front,dst=/rubrica-front,readonly"   -e TZ=UTC -e ENVIRONMENT=development -e PYTEST_DISABLE_PLUGIN_AUTOLOAD=1   -e PYTHONPATH=.:apps/auth_api/src:apps/core_api/src:apps/eventing_api/src:apps/notification_api/src:apps/observability_api/src:apps/worker/src:packages/shared_kernel/src   -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_PORT=5432 -e POSTGRES_USER=rubrica -e POSTGRES_PASSWORD=rubrica   -e REDIS_URL=redis://127.0.0.1:6379/0 -e RUBRICA_TEST_REDIS_URL=redis://127.0.0.1:6379/15   -e RUBRICA_DATABASE_TESTS=1 -e DOCUMENT_STORAGE_PATH=/tmp/rubrica-test-documents   "$tools_image" bash -euc '
    python -m toolbox.checks.integration_test_services
    python -m toolbox.database.migrate all
    python -m pytest --tb=short -o junit_family=xunit1 --junitxml=/tmp/backend-qa.xml
    python -c '"'"'import xml.etree.ElementTree as ET
suite = ET.parse("/tmp/backend-qa.xml").getroot().find("testsuite")
assert suite is not None
counts = {name: int(suite.get(name, "0")) for name in ("tests", "errors", "failures", "skipped")}
if not counts["tests"] or any(counts[name] for name in ("errors", "failures", "skipped")):
    raise SystemExit(f"[erro] Relatório do backend: {counts}")
print("[ok] Backend:", counts["tests"], "testes aprovados")'"'"'
  ' | tee "$scratch/backend.log"

printf '\n[qa] Frontend %s em Node 24 descartável\n' "${frontend_commit:0:7}"
git -C "$frontend" archive "$frontend_commit"   | docker run --rm -i -e TZ=UTC node:24 bash -euc '
      mkdir /app
      cd /app
      tar -xf -
      npm install --global --ignore-scripts "$(node -p "require(\"./package.json\").packageManager")"
      npm ci --no-audit --no-fund
      npm test -- --watch=false --reporters=json --output-file=/tmp/frontend-qa.json
      node -e '"'"'const report = require("/tmp/frontend-qa.json");
      if (!report.numPassedTests || report.numFailedTests !== 0 || report.numPendingTests !== 0) {
        console.error("[erro] Frontend:", report.numPassedTests, "aprovados,", report.numFailedTests, "falhas,", report.numPendingTests, "pulados");
        process.exit(1);
      }
      console.log("[ok] Frontend:", report.numPassedTests, "testes aprovados");'"'"'
    ' | tee "$scratch/frontend.log"

backend_approved="$(approved_count Backend "$scratch/backend.log")" || error "Contagem do backend indisponível."
frontend_approved="$(approved_count Frontend "$scratch/frontend.log")" || error "Contagem do frontend indisponível."
printf '\n[ok] Bateria completa aprovada\nBackend: %d\nFrontend: %d\nTotal aprovado: %d\n' \
  "$backend_approved" "$frontend_approved" "$((backend_approved + frontend_approved))"
