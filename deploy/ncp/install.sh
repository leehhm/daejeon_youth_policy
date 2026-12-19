#!/usr/bin/env bash
# 새 Ubuntu VM에서 실행합니다. 선택 인자는 AWS에서 만든 SQLite 백업입니다.
set -euo pipefail

if (( EUID != 0 || $# > 1 )); then
    echo "사용법: sudo bash deploy/ncp/install.sh [백업.sqlite3]" >&2
    exit 2
fi

app_dir=/opt/daejeon-policy
state_dir=/var/lib/daejeon-policy
config=/etc/daejeon-policy.env
mysql_config=/etc/daejeon-policy-mysql.env
if [[ ! -s "$mysql_config" ]]; then
    echo "README의 Cloud DB for MySQL 설정 단계에서 DB 접속 파일을 먼저 준비해주세요." >&2
    exit 1
fi
chmod 0600 "$mysql_config"
for key in HOST PORT DATABASE USER PASSWORD SSL_CA; do
    if ! grep -q "^POLICY_MYSQL_${key}=." "$mysql_config"; then
        echo "$mysql_config 파일의 POLICY_MYSQL_${key} 값을 입력해주세요." >&2
        exit 1
    fi
done
ca_file=$(sed -n 's/^POLICY_MYSQL_SSL_CA=//p' "$mysql_config")
if [[ ! -s "$ca_file" ]]; then
    echo "POLICY_MYSQL_SSL_CA에 지정한 CA 번들 파일을 확인해주세요." >&2
    exit 1
fi
database="$state_dir/conversations.sqlite3"
snapshot=${1:-}
if [[ -n "$snapshot" ]]; then
    snapshot=$(realpath -e -- "$snapshot")
    if [[ -e "$config" || -e "$database" || -e "$database-wal" || -e "$database-shm" ]]; then
        echo "기존 설치 또는 상담 DB가 있어 백업을 가져오지 않았습니다." >&2
        exit 1
    fi
    if [[ -s "$snapshot-wal" || -s "$snapshot-journal" ]]; then
        echo "사용 중인 DB 대신 SQLite .backup 명령으로 만든 백업 파일을 지정해주세요." >&2
        exit 1
    fi
fi
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

apt-get update
apt-get install -y ca-certificates curl zstd pciutils python3-venv libgomp1 sqlite3
if [[ -n "$snapshot" ]]; then
    if [[ $(sqlite3 -readonly "$snapshot" 'PRAGMA quick_check;') != ok ]]; then
        echo "상담 DB 무결성 검사를 통과하지 못했습니다." >&2
        exit 1
    fi
    record_count=$(sqlite3 -readonly "$snapshot" 'SELECT count(record_id) FROM exchanges;')
    echo "이전할 상담 기록 수: $record_count"
fi

if ! command -v ollama >/dev/null; then
    installer=$(mktemp)
    trap 'rm -f -- "$installer"' EXIT
    curl -fsSL https://ollama.com/install.sh -o "$installer"
    sh "$installer"
fi
systemctl enable --now ollama.service
if [[ ! -e "$config" ]]; then
    curl -fsS --retry 15 --retry-connrefused --retry-delay 2 http://127.0.0.1:11434/api/version
    model=$(sed -n 's/^OLLAMA_MODEL=//p' deploy/ncp/daejeon-policy.env)
    ollama show "$model" >/dev/null 2>&1 || ollama pull "$model"
fi

if ! id -u daejeon-policy >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$state_dir" --no-create-home \
        --shell /usr/sbin/nologin daejeon-policy
fi
install -d -m 0755 "$app_dir"
install -m 0644 requirements.txt "$app_dir/"
python3 -m venv "$app_dir/.venv"
python_bin="$app_dir/.venv/bin/python"
"$python_bin" -m pip install --upgrade pip
# 검색용 PyTorch는 CPU 버전으로 설치합니다. Ollama의 GPU 사용 여부와는 별개입니다.
"$python_bin" -m pip install --index-url https://download.pytorch.org/whl/cpu torch
"$python_bin" -m pip install -r "$app_dir/requirements.txt"
"$python_bin" -m pip check

install -m 0644 app.py rag.py search_engine.py housing_eligibility.py conversation_store.py policy_store.py \
    daejeon-youth-policy-compass-fastapi.html daejeon-youth-policy-compass-no-rag.html \
    daejeon_youth_policy_detail_all.csv "$app_dir/"
if [[ -n "$snapshot" ]]; then
    install -d -m 0700 -o daejeon-policy -g daejeon-policy "$state_dir"
    install -m 0600 -o daejeon-policy -g daejeon-policy "$snapshot" "$database"
fi
if [[ ! -e "$config" ]]; then
    install -m 0600 deploy/ncp/daejeon-policy.env "$config"
fi
install -m 0644 deploy/ncp/daejeon-policy.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable daejeon-policy.service
systemctl restart daejeon-policy.service

echo "검색 모델을 불러오는 중입니다. 첫 실행은 몇 분 걸릴 수 있습니다."
for attempt in {1..300}; do
    if curl -fs --max-time 3 http://127.0.0.1:18001/ >/dev/null; then
        python3 deploy/ncp/check.py
        exit 0
    fi
    if systemctl is-failed --quiet daejeon-policy.service ||
        [[ $(systemctl show -p SubState --value daejeon-policy.service) == auto-restart ]]; then
        break
    fi
    sleep 2
done
echo "시작 상태를 확인해주세요. journalctl -u daejeon-policy -n 60 --no-pager" >&2
exit 1
