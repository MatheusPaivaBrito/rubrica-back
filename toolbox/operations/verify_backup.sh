#!/usr/bin/env bash
set -euo pipefail

backup_dir="${1:-}"
if [[ -z "${backup_dir}" || ! -d "${backup_dir}" ]]; then
  echo "Usage: $0 backups/YYYYmmddTHHMMSSZ" >&2
  exit 2
fi

backup_dir="$(cd "${backup_dir}" && pwd)"
(
  cd "${backup_dir}"
  if [[ ! -f documents.tar.gz && ! -f databases.tar.gz ]]; then
    echo "[error] Backup has no document or database archive" >&2
    exit 1
  fi
  for file in manifest.txt documents.tar.gz databases.tar.gz; do
    [[ -f "${file}" ]] || continue
    if ! awk -v file="${file}" 'substr($0, 67) == file { matches++ } END { exit matches != 1 }' SHA256SUMS; then
      echo "[error] Expected one checksum for ${file}" >&2
      exit 1
    fi
  done
  sha256sum --check --strict SHA256SUMS
)

if [[ -f "${backup_dir}/documents.tar.gz" ]]; then
  tar -tzf "${backup_dir}/documents.tar.gz" >/dev/null
fi

if [[ ! -f "${backup_dir}/databases.tar.gz" ]]; then
  echo "[ok] Checksums valid; document archive readable"
  exit 0
fi

work="$(mktemp -d)"
container="rubrica-backup-verify-$(date +%s)-$$"
password="temporary-restore-password-$$"
cleanup() {
  docker rm -f "${container}" >/dev/null 2>&1 || true
  rm -rf -- "${work}"
}
trap cleanup EXIT

tar -C "${work}" -xzf "${backup_dir}/databases.tar.gz"

docker run --detach --name "${container}" \
  --env POSTGRES_PASSWORD="${password}" \
  --volume "${work}:/backup:ro" \
  postgres:16-alpine >/dev/null

wait_for_postgres() {
  for _ in $(seq 1 30); do
    if docker exec "${container}" psql --username postgres --dbname postgres --command "SELECT 1" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  return 1
}

wait_for_postgres
# The official image briefly starts PostgreSQL while initializing, then restarts
# it. Wait past that handoff and confirm the final server before restoring.
sleep 2
wait_for_postgres

if [[ -f "${work}/roles.sql" ]]; then
  docker exec -i "${container}" psql --username postgres --set ON_ERROR_STOP=1 < "${work}/roles.sql"
fi
restored=0
for dump in "${work}"/*.dump; do
  [[ -e "${dump}" ]] || continue
  database="$(basename "${dump}" .dump)"
  case "${database}" in *[!A-Za-z0-9_-]*) echo "[error] Unsafe database name" >&2; exit 1;; esac
  docker exec "${container}" createdb --username postgres "${database}"
  docker exec "${container}" pg_restore --username postgres --dbname "${database}" --exit-on-error "/backup/$(basename "${dump}")"
  restored=$((restored + 1))
done

if [[ "${restored}" -eq 0 ]]; then
  echo "[error] No database dumps found" >&2
  exit 1
fi

echo "[ok] Checksums valid; ${restored} databases restored in an isolated PostgreSQL container"
